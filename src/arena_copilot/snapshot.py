"""Reject incomplete/tampered snapshots before any query or prompt uses them."""

import hashlib
import json
import math
import re
from collections import defaultdict
from fractions import Fraction
from graphlib import CycleError, TopologicalSorter
from pathlib import Path, PurePosixPath
from datetime import datetime, timezone

import pyarrow.parquet as pq
from pydantic import BaseModel, ConfigDict, Field

REQUIRED = {"catalog.json", "metrics.json", "lineage.json", "quality.json", "incidents.json",
            "predictions.json", "model_report.json", "gold/matches.parquet", "gold/team_stats.parquet"}


class SnapshotError(ValueError):
    pass


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: str
    dataset_version: str = Field(pattern=r"^[a-f0-9]{16}$")
    producer_version: str
    generated_at: str
    as_of: str
    data_kind: str
    providers: list[str]
    files: dict[str, str]


def utc_time(value: str) -> datetime:
    if not isinstance(value, str):
        raise SnapshotError("Snapshot timestamps must be ISO 8601 strings")
    # Truncation by fromisoformat could move later evidence onto the cutoff.
    if re.search(r"[.,][0-9]{6}0*[1-9]", value):
        raise SnapshotError("Snapshot timestamps must be exact to microsecond precision")
    # fromisoformat normalizes +00:60 to +01:00 and +00:00:60 to +00:01.
    offset = re.search(r"[+-][0-9]{2}:?([0-9]{2})(?::?([0-9]{2}))?(?:[.,][0-9]+)?\Z", value)
    if offset and any(int(part) >= 60 for part in offset.groups("00")):
        raise SnapshotError("UTC offset minutes and seconds must be below 60")
    # A subsecond offset from UTC can be silently parsed as zero.
    if re.search(r"[+-][0-9]{2}(?::?[0-9]{2}){0,2}[.,]0*[1-9]", value):
        raise SnapshotError("Snapshot timestamps cannot use a fractional UTC offset")
    # Let the ISO parser handle a trailing Z without synthesizing an offset.
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise SnapshotError("Snapshot timestamps must be timezone-aware")
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError as error:
        raise SnapshotError("Snapshot timestamps must be representable in UTC") from error


def snapshot_fingerprint(manifest: dict) -> str:
    # Source event identity and export/package identity serve different purposes.
    payload = {key: manifest[key] for key in ("schema_version", "producer_version", "files")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _unique_json_fields(pairs, label):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise SnapshotError(f"Duplicate {label} key: {key}")
        fields[key] = value
    return fields


def _read_json(path, label):
    def finite(token):
        # parse_constant covers NaN and infinities, parse_float also catches overflow.
        value = float(token)
        if not math.isfinite(value):
            raise SnapshotError(f"Non-finite {label} number")
        return value

    try:
        return json.loads(path.read_text(encoding="utf-8"),
                          parse_constant=finite, parse_float=finite,
                          object_pairs_hook=lambda pairs: _unique_json_fields(pairs, label))
    except RecursionError as error:
        raise SnapshotError("Malformed snapshot payload") from error


def _validate_quality(root):
    quality = _read_json(root / "quality.json", "snapshot quality")
    if not isinstance(quality, dict):
        raise SnapshotError("Invalid canonical quality document")
    summary, checks = quality.get("summary"), quality.get("checks")
    if (not isinstance(summary, dict) or summary.get("last_run_status") != "succeeded"
            or any(type(summary.get(key)) is not int or summary[key] < 0 for key in ("valid_events", "quarantined"))):
        raise SnapshotError("Invalid canonical quality summary")
    if not isinstance(checks, list) or any(
        not isinstance(row, dict)
        or any(not isinstance(row.get(key), str) or not row[key].strip() for key in ("rule", "table", "severity"))
        or any(type(row.get(key)) is not int or row[key] < 0 for key in ("passed", "failed"))
        for row in checks
    ):
        raise SnapshotError("Invalid canonical quality checks")
    groups = set()
    for row in checks:
        key = (row["rule"], row["table"], row["severity"])
        if row["table"] != "bronze_events" or row["severity"] not in ("warning", "error"):
            raise SnapshotError("Invalid canonical quality scope")
        if key in groups or not row["failed"] or row["passed"] != summary["valid_events"]:
            raise SnapshotError("Invalid canonical quality failure group")
        groups.add(key)
    if sum(row["failed"] for row in checks) != summary["quarantined"]:
        raise SnapshotError("Invalid canonical quality quarantine total")


def _validate_incidents(root):
    incidents = _read_json(root / "incidents.json", "snapshot incidents")
    if not isinstance(incidents, list):
        raise SnapshotError("Invalid canonical incidents document")
    seen = set()
    required_text = ("incident_id", "rule", "table", "severity", "description", "status", "remediation")
    for incident in incidents:
        if (not isinstance(incident, dict)
                or any(not isinstance(incident.get(key), str) or not incident[key].strip() for key in required_text)
                or type(incident.get("event_count")) is not int or incident["event_count"] <= 0):
            raise SnapshotError("Invalid canonical incident record")
        incident_id = incident["incident_id"]
        if incident_id in seen:
            raise SnapshotError("Duplicate canonical incident ID")
        seen.add(incident_id)


def _validate_metrics(root, catalog):
    metrics = _read_json(root / "metrics.json", "snapshot metrics")
    if not isinstance(metrics, list):
        raise SnapshotError("Invalid canonical metrics document")
    tables = {table["name"] for table in catalog}
    names = set()
    for metric in metrics:
        if (not isinstance(metric, dict)
                or any(not isinstance(metric.get(key), str) or not metric[key].strip()
                       for key in ("name", "table", "unit", "description", "formula"))
                or metric["table"] not in tables or metric["name"] in names):
            raise SnapshotError("Invalid canonical metric definition")
        names.add(metric["name"])


def _validate_lineage(root, catalog):
    lineage = _read_json(root / "lineage.json", "snapshot lineage")
    if not isinstance(lineage, list):
        raise SnapshotError("Invalid canonical lineage document")
    nodes = {table["name"] for table in catalog} | {"provider_api_or_replay", "bronze_events", "predictions"}
    graph = TopologicalSorter()
    seen = set()
    for edge in lineage:
        if not isinstance(edge, dict) or any(
            not isinstance(edge.get(key), str) or not edge[key].strip()
            for key in ("source", "target", "transformation")
        ):
            raise SnapshotError("Invalid canonical lineage edge")
        source, target = edge["source"], edge["target"]
        if source not in nodes or target not in nodes or (source, target) in seen:
            raise SnapshotError("Invalid canonical lineage reference")
        seen.add((source, target))
        graph.add(target, source)
    try:
        graph.prepare()
    except CycleError as error:
        raise SnapshotError("Invalid canonical lineage cycle") from error


def _validate_catalog(root):
    tables = _read_json(root / "catalog.json", "snapshot catalog")
    if not isinstance(tables, list):
        raise SnapshotError("Invalid canonical catalog document")
    names = set()
    for table in tables:
        if (not isinstance(table, dict)
                or any(not isinstance(table.get(key), str) or not table[key].strip()
                       for key in ("name", "layer", "description"))
                or not isinstance(table.get("columns"), list)):
            raise SnapshotError("Invalid canonical catalog table")
        if table["name"] in names:
            raise SnapshotError("Duplicate canonical catalog table name")
        names.add(table["name"])
        columns = set()
        for column in table["columns"]:
            if (not isinstance(column, dict)
                    or any(not isinstance(column.get(key), str) or not column[key].strip()
                           for key in ("name", "type", "description"))):
                raise SnapshotError("Invalid canonical catalog column")
            if column["name"] in columns:
                raise SnapshotError("Duplicate canonical catalog column name")
            columns.add(column["name"])
    return tables


def _validate_catalog_schemas(root, tables, schemas, files):
    primary_keys = {"matches": ["match_id"], "team_stats": ["sport", "team_id"],
                    "match_history": ["match_id", "revision"]}
    for table in tables:
        name = table["name"]
        parquet = f"gold/{name}.parquet"
        if name not in primary_keys or parquet not in files:
            continue
        schema = schemas[name] if name in schemas else pq.read_schema(root / parquet)
        columns = {column["name"]: column["type"] for column in table["columns"]}
        if table["layer"] != "gold" or columns != {field.name: str(field.type) for field in schema}:
            raise SnapshotError(f"Declared canonical catalog schema disagrees with {name} Parquet")
        if "primary_key" in table and table["primary_key"] != primary_keys[name]:
            raise SnapshotError(f"Declared canonical catalog primary key disagrees with {name} identity")


def _valid_match_scores(match):
    return all(
        (score is None and match["status"] != "finished") or (type(score) is int and 0 <= score <= 50)
        for score in (match["score_a"], match["score_b"])
    )


def _valid_series_length(best_of):
    return type(best_of) is int and 1 <= best_of <= 9


def _valid_valorant_result(match):
    best_of = match.get("best_of")
    if not _valid_series_length(best_of) or best_of % 2 == 0:
        return False
    needed = best_of // 2 + 1
    a, b = match["score_a"], match["score_b"]
    return max(a, b) == needed and min(a, b) < needed


def _validate_match_history(path, schema, matches, cutoff):
    # SportsCatalog uses the historical participants and scores to compute pre-match form.
    participants = ("team_a_id", "team_a", "team_b_id", "team_b")
    fields = ["match_id", "revision", "sport", "observed_at", "status", "start_time", "completed_at",
              "competition", *participants, "score_a", "score_b"]
    if not set(fields) <= set(schema.names):
        raise SnapshotError("Invalid match history schema")
    if "best_of" in schema.names:
        fields.append("best_of")
    observations = defaultdict(dict)
    for batch in pq.ParquetFile(path).iter_batches(columns=fields):
        for row in batch.to_pylist():
            match_id, revision = row["match_id"], row["revision"]
            if (not isinstance(match_id, str) or match_id not in matches
                or type(revision) is not int or revision < 1
                or row["sport"] != matches[match_id]["sport"]):
                raise SnapshotError("Invalid match history identity")
            if row["status"] not in ("scheduled", "running", "finished", "cancelled", "postponed"):
                raise SnapshotError("Invalid match history status")
            if (any(not isinstance(row[key], str) or not row[key].strip() for key in (*participants, "competition"))
                    or any(row[key] != matches[match_id][key] for key in ("team_a_id", "team_b_id"))):
                raise SnapshotError("Invalid match history participants or competition")
            revisions = observations[match_id]
            if revision in revisions:
                raise SnapshotError("Duplicate match history revision")
            observed_at = row["observed_at"]
            if not isinstance(observed_at, str):
                raise SnapshotError("Invalid match history observation")
            try:
                observed = utc_time(observed_at)
            except ValueError as error:
                raise SnapshotError("Invalid match history observation") from error
            if observed > cutoff:
                raise SnapshotError("Invalid match history observation exceeds the snapshot cutoff")
            try:
                start = utc_time(row["start_time"])
            except ValueError as error:
                raise SnapshotError("Invalid match history kickoff") from error
            if "best_of" in row and not _valid_series_length(row["best_of"]):
                raise SnapshotError("Invalid match history series length")
            if not _valid_match_scores(row):
                raise SnapshotError("Invalid match history score")
            if row["status"] == "finished":
                if row["sport"] == "valorant" and not _valid_valorant_result(row):
                    raise SnapshotError("Invalid match history VALORANT series score")
                try:
                    completed = utc_time(row["completed_at"])
                except ValueError as error:
                    raise SnapshotError("Invalid match history completion") from error
                if not start < completed <= observed:
                    raise SnapshotError("Invalid match history completion")
            elif row["completed_at"] is not None:
                raise SnapshotError("Invalid match history completion for unfinished match")
            current = matches[match_id]
            if revision == current.get("revision") and any(
                row[key] != current[key] for key in ("status", "score_a", "score_b")
            ):
                raise SnapshotError("Current match history revision disagrees with the canonical result")
            revisions[revision] = observed
    for match_id, revisions in observations.items():
        ordered = [observed for _, observed in sorted(revisions.items())]
        if any(before >= after for before, after in zip(ordered, ordered[1:])):
            raise SnapshotError("Canonical match history observations must increase with revision")
        # Earlier rows can contain corrections and physical order is irrelevant.
        match = matches[match_id]
        if "revision" in match and (type(match["revision"]) is not int or match["revision"] != max(revisions)):
            raise SnapshotError("Latest match history revision disagrees with canonical match")


def _validate_model_report(root, cutoff, data_kind):
    report = _read_json(root / "model_report.json", "snapshot model report")
    if not isinstance(report, dict) or not isinstance(report.get("sports", {}), dict):
        raise SnapshotError("Invalid canonical model report")
    if report.get("data_kind", data_kind) != data_kind:
        raise SnapshotError("Canonical model report data kind differs from the snapshot")
    # Arena emits a status-only report when model training is disabled.
    if report.get("sports") or "available_as_of" in report:
        try:
            available = utc_time(report.get("available_as_of"))
        except ValueError as error:
            raise SnapshotError("Invalid canonical model report cutoff") from error
        if available != cutoff:
            raise SnapshotError("Canonical model report cutoff differs from the snapshot")
    for sport, card in report.get("sports", {}).items():
        if (sport not in {"football", "valorant"} or not isinstance(card, dict) or "sport" in card
                or not isinstance(card.get("status"), str) or not card["status"].strip()):
            raise SnapshotError("Invalid canonical model card")
        if card.get("data_kind", data_kind) != data_kind:
            raise SnapshotError("Canonical model card data kind differs from the snapshot")
        if card["status"] == "evaluated":
            if type(card.get("train_samples")) is not int or card["train_samples"] <= 0:
                raise SnapshotError("Invalid canonical model training sample count")
            if "validation" not in card or "test" not in card:
                raise SnapshotError("Missing canonical model validation or test results")
            try:
                train_end = utc_time(card.get("train_last_kickoff"))
                validation_start = utc_time(card.get("validation_first_kickoff"))
                test_start = utc_time(card.get("test_first_kickoff"))
            except ValueError as error:
                raise SnapshotError("Invalid canonical model split timestamp") from error
            # The producer keeps simultaneous kickoffs in the same partition.
            if not train_end < validation_start < test_start:
                raise SnapshotError("Invalid canonical model split order")
            if test_start > cutoff:
                raise SnapshotError("Canonical model test split starts after the observation cutoff")
        for split in ("validation", "test"):
            if split not in card:
                continue
            comparison = card[split]
            for role in ("model", "frequency_baseline"):
                metrics = comparison.get(role) if isinstance(comparison, dict) else None
                if (not isinstance(metrics, dict) or type(metrics.get("samples")) is not int
                        or metrics["samples"] <= 0):
                    raise SnapshotError("Invalid canonical model metric samples")
                # Arena sums squared class errors. Two distinct one-hot vectors have squared distance 2.
                for name, upper in (("accuracy", 1), ("log_loss", None), ("multiclass_brier", 2)):
                    value = metrics.get(name)
                    if (type(value) not in (int, float) or not 0 <= value < float("inf")
                            or (upper is not None and value > upper)):
                        raise SnapshotError(f"Invalid canonical model metric: {name}")
            if comparison["model"]["samples"] != comparison["frequency_baseline"]["samples"]:
                raise SnapshotError(f"Mismatched canonical model comparison sample counts for {sport} {split}")
            # Arena reports unweighted accuracy, with no rounding before serialization.
            for role in ("model", "frequency_baseline"):
                metrics = comparison[role]
                samples = metrics["samples"]
                correct = round(Fraction(metrics["accuracy"]) * samples)
                if correct / samples != metrics["accuracy"]:
                    raise SnapshotError(f"Impossible accuracy for {sport} {split} {role} sample count")


def _is_document(path):
    # Retriever's docs/*.md glob includes the filename ".md", which has no suffix.
    return path.parent == PurePosixPath("docs") and path.name.endswith(".md")


def validate_snapshot(root: Path) -> dict:
    try:
        root = Path(root).resolve(strict=True)
        manifest_path = root / "manifest.json"
        if manifest_path.is_symlink() or manifest_path.stat().st_size > 2_000_000:
            raise SnapshotError("Unsafe manifest")
        data = _read_json(manifest_path, "snapshot manifest")
        manifest = Manifest.model_validate(data).model_dump()
        if manifest["schema_version"] != "2.0" or manifest["data_kind"] not in ("synthetic", "api"):
            raise SnapshotError("Unsupported snapshot contract or data kind")
        version = manifest["producer_version"]
        if not version.strip() or any(ord(char) < 32 or ord(char) == 127 for char in version):
            raise SnapshotError("Invalid snapshot producer version")
        generated = utc_time(manifest["generated_at"])
        cutoff = utc_time(manifest["as_of"])
        if generated < cutoff:
            raise SnapshotError("Snapshot was generated before its observation cutoff")
        providers = manifest["providers"]
        if len(providers) != len(set(providers)):
            raise SnapshotError("Duplicate provider in snapshot manifest")
        if (manifest["data_kind"] == "synthetic" and providers != ["synthetic"]
            or manifest["data_kind"] == "api" and (not providers
                or not set(providers) <= {"football-data", "pandascore"})):
            raise SnapshotError("Provider provenance disagrees with data kind")
        files = manifest["files"]
        has_evidence = any(_is_document(PurePosixPath(name)) for name in files)
        if not REQUIRED <= set(files) or not has_evidence:
            raise SnapshotError("Required snapshot payload is missing")
        actual = set()
        for item in root.rglob("*"):
            if item.is_symlink():
                raise SnapshotError("Symlinks are forbidden")
            relative = item.relative_to(root)
            if item.is_file():
                if item != manifest_path:
                    actual.add(relative.as_posix())
            elif _is_document(relative):
                raise SnapshotError(f"Unusable snapshot document: {relative}")
        if actual != set(files):
            raise SnapshotError("Snapshot has missing or extra files")
        total = 0
        for name, expected in files.items():
            pure = PurePosixPath(name)
            if (pure.is_absolute() or ".." in pure.parts or "\\" in name or ":" in name
                or str(pure) != name or len(expected) != 64):
                raise SnapshotError("Unsafe manifest path or checksum")
            item = root.joinpath(*pure.parts)
            if not item.resolve().is_relative_to(root):
                raise SnapshotError("Snapshot path escapes root")
            total += item.stat().st_size
            if total > 512_000_000:
                raise SnapshotError("Snapshot exceeds the local-demo size limit")
            contents = None
            if _is_document(pure):
                contents = item.read_bytes()
                checksum = hashlib.sha256(contents).hexdigest()
            else:
                with item.open("rb") as stream:
                    checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            if checksum != expected:
                raise SnapshotError(f"Checksum mismatch: {name}")
            if contents is not None:
                try:
                    document = contents.decode("utf-8")
                except UnicodeDecodeError as error:
                    raise SnapshotError(f"Unusable snapshot document: {name}") from error
                if not document or document.isspace():
                    raise SnapshotError(f"Unusable snapshot document: {name}")
                del document
            del contents
        _validate_quality(root)
        _validate_incidents(root)
        _validate_model_report(root, cutoff, manifest["data_kind"])
        catalog = _validate_catalog(root)
        _validate_lineage(root, catalog)
        team_fields = ("team_a_id", "team_a", "team_b_id", "team_b")
        match_fields = ["match_id", "sport", "competition", *team_fields, "status", "start_time",
                        "observed_at", "completed_at", "score_a", "score_b", "best_of"]
        outcome_fields = ("wins", "draws", "losses")
        aggregate_scores = ("score_for", "score_against")
        aggregate_fields = (*outcome_fields, *aggregate_scores)
        team_stat_fields = ["sport", "team_id", "team_name", "matches", "win_rate", "last_match_at", *aggregate_fields]
        schemas = {}
        for table, columns in {"matches": set(match_fields), "team_stats": set(team_stat_fields)}.items():
            schema = pq.read_schema(root / f"gold/{table}.parquet")
            if not columns <= set(schema.names):
                raise SnapshotError(f"Invalid {table} table schema")
            schemas[table] = schema
        team_totals = {}
        team_names = {}
        team_completions = {}
        team_rows = pq.read_table(root / "gold/team_stats.parquet", columns=team_stat_fields).to_pylist()
        for team in team_rows:
            sport, team_id = team["sport"], team["team_id"]
            if sport not in ("football", "valorant") or not isinstance(team_id, str) or not team_id:
                raise SnapshotError("Invalid team statistics identity")
            key = (sport, team_id)
            if key in team_totals:
                raise SnapshotError("Duplicate team statistics identity")
            played = team["matches"]
            outcomes = tuple(team[field] for field in outcome_fields)
            rate = team["win_rate"]
            if (not isinstance(team["team_name"], str) or not team["team_name"]
                or type(played) is not int or played <= 0
                or any(type(count) is not int or count < 0 for count in outcomes)
                or any(type(team[field]) is not int or team[field] < 0 for field in aggregate_scores)
                or sum(outcomes) != played
                or (sport == "valorant" and team["draws"] != 0)
                or type(rate) not in (int, float) or not 0 <= rate <= 1
                or not math.isclose(rate, team["wins"] / played, rel_tol=1e-9)):
                raise SnapshotError("Invalid team statistics values")
            team_totals[key] = {field: team[field] for field in aggregate_fields}
            team_names[key] = team["team_name"]
            team_completions[key] = utc_time(team["last_match_at"])
        predictions = _read_json(root / "predictions.json", "predictions JSON")
        if not isinstance(predictions, list):
            raise SnapshotError("Predictions must be an array")
        if "revision" in schemas["matches"].names:
            match_fields.append("revision")
        rows = pq.read_table(root / "gold/matches.parquet", columns=match_fields).to_pylist()
        matches = {}
        match_names = {}
        match_completions = {}
        match_totals = defaultdict(lambda: dict.fromkeys(aggregate_fields, 0))
        for match in rows:
            match_id = match["match_id"]
            if (not isinstance(match_id, str) or not match_id.strip() or match["sport"] not in ("football", "valorant")
                or match["status"] not in ("scheduled", "running", "finished", "cancelled", "postponed")):
                raise SnapshotError("Invalid canonical match identity, sport or status")
            if not isinstance(match["competition"], str) or not match["competition"].strip():
                raise SnapshotError("Invalid canonical match competition")
            if match_id in matches:
                raise SnapshotError("Duplicate canonical match identity")
            if (any(not isinstance(match[field], str) or not match[field].strip() for field in team_fields)
                or match["team_a_id"] == match["team_b_id"]):
                raise SnapshotError("Invalid canonical match teams")
            if not _valid_match_scores(match):
                raise SnapshotError("Invalid canonical match score")
            best_of = match["best_of"]
            valid_series_length = _valid_series_length(best_of)
            if not valid_series_length and (match["status"] != "finished" or match["sport"] != "valorant"):
                raise SnapshotError("Invalid canonical match series length")
            start = utc_time(match["start_time"])
            observation = match["observed_at"]
            if not isinstance(observation, str):
                raise SnapshotError("Invalid canonical match observation")
            observed = utc_time(observation)
            if observed > cutoff:
                raise SnapshotError("Invalid canonical match observation after snapshot cutoff")
            for side in ("a", "b"):
                key = (match["sport"], match[f"team_{side}_id"])
                name_order = (observed, match_id)
                previous = match_names.get(key)
                if previous is None or name_order > previous[0]:
                    match_names[key] = (name_order, match[f"team_{side}"])
            completion = match["completed_at"]
            if match["status"] == "finished":
                if not isinstance(completion, str):
                    raise SnapshotError("Invalid canonical match completion")
                completed = utc_time(completion)
                if not start < completed <= observed:
                    raise SnapshotError("Invalid canonical match completion")
                if match["sport"] == "valorant" and not _valid_valorant_result(match):
                    raise SnapshotError("Invalid completed VALORANT series score")
                for side, opponent in (("a", "b"), ("b", "a")):
                    key = match["sport"], match[f"team_{side}_id"]
                    match_completions[key] = max(match_completions.get(key, completed), completed)
                    totals = match_totals[key]
                    score, other_score = match[f"score_{side}"], match[f"score_{opponent}"]
                    totals["score_for"] += score
                    totals["score_against"] += other_score
                    totals["wins"] += int(score > other_score)
                    totals["draws"] += int(score == other_score)
                    totals["losses"] += int(score < other_score)
            elif completion is not None:
                raise SnapshotError("Invalid canonical match completion")
            matches[match_id] = match
        if team_totals != match_totals:
            raise SnapshotError("Team statistics disagree with canonical match totals")
        if any(team_names[key] != match_names[key][1] for key in team_names):
            raise SnapshotError("Team statistics names disagree with latest canonical match names")
        if team_completions != match_completions:
            raise SnapshotError("Team statistics last-match times disagree with canonical completions")
        prediction_ids = set()
        for prediction in predictions:
            match_id = prediction["match_id"]
            if match_id in prediction_ids:
                raise SnapshotError("Duplicate prediction for canonical match")
            if prediction["sport"] not in ("football", "valorant"):
                raise SnapshotError("Prediction sport is unsupported")
            model = prediction.get("model")
            if not isinstance(model, str) or not model.strip():
                raise SnapshotError("Prediction model must be a nonblank string")
            probs = prediction["probabilities"]
            classes = {"a", "b", "draw"} if prediction["sport"] == "football" else {"a", "b"}
            if (not isinstance(probs, dict) or set(probs) != classes
                or any(type(p) not in (int, float) or not 0 <= p <= 1 for p in probs.values())
                or not math.isclose(sum(probs.values()), 1.0, abs_tol=1e-6)
                or prediction["data_kind"] != manifest["data_kind"]):
                raise SnapshotError("Prediction contract mismatch")
            match = matches.get(match_id)
            if (not match or match["sport"] != prediction["sport"] or match["status"] != "scheduled"
                or utc_time(prediction["as_of"]) != cutoff
                or utc_time(prediction["as_of"]) >= utc_time(match["start_time"])):
                raise SnapshotError("Prediction is not consistent with its match or observation cutoff")
            if ((prediction.get("team_a"), prediction.get("team_b")) != (match["team_a"], match["team_b"])
                or utc_time(prediction["start_time"]) != utc_time(match["start_time"])):
                raise SnapshotError("Prediction teams or kickoff do not match the canonical match")
            evidence = prediction.get("evidence")
            if (not isinstance(evidence, dict) or "latest_result_used" not in evidence
                or utc_time(evidence.get("feature_cutoff")) != cutoff):
                raise SnapshotError("Prediction feature evidence does not match the observation cutoff")
            if model == "scaled_logistic_v1":
                for side in ("a", "b"):
                    count = evidence.get(f"historical_matches_{side}")
                    form = evidence.get(f"recent_form_{side}")
                    elo = evidence.get(f"elo_{side}")
                    # Arena skips fixtures with fewer than three prior matches for either team.
                    if (type(count) is not int or count < 3
                            or type(form) not in (int, float) or not 0 <= form <= 1
                            or type(elo) not in (int, float) or not -math.inf < elo < math.inf):
                        raise SnapshotError(f"Prediction feature evidence is invalid for team {side}")
                    # Arena averages the last five outcomes. A football draw earns half a point.
                    units = min(count, 5) * (2 if prediction["sport"] == "football" else 1)
                    if not math.isclose(form * units, round(form * units), rel_tol=0, abs_tol=1e-12):
                        raise SnapshotError(f"Impossible recent form for team {side}")
            latest_result = evidence["latest_result_used"]
            if latest_result is not None and utc_time(latest_result) > cutoff:
                raise SnapshotError("Prediction feature evidence uses a result after the observation cutoff")
            prediction_ids.add(match_id)
        if "gold/match_history.parquet" in files:
            history_path = root / "gold/match_history.parquet"
            schemas["match_history"] = pq.read_schema(history_path)
            _validate_match_history(history_path, schemas["match_history"], matches, cutoff)
        _validate_catalog_schemas(root, catalog, schemas, files)
        _validate_metrics(root, catalog)
        return manifest
    except SnapshotError:
        raise
    except (ValueError, KeyError, OSError, TypeError) as error:
        raise SnapshotError("Malformed snapshot payload") from error


def default_fixture() -> Path:
    return Path(__file__).parent / "showcase"
