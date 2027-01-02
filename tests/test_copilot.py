import hashlib
import json
import shutil
from datetime import datetime, timedelta, timezone

import pytest
import pyarrow as pa
import pyarrow.parquet as pq
from fastapi.testclient import TestClient

from arena_copilot.agent import Copilot, ModelUnavailable
from arena_copilot.api import create_app
from arena_copilot.snapshot import SnapshotError, default_fixture, validate_snapshot
from arena_copilot.tools import Tools


def test_fixture_is_independent_and_consistent():
    manifest = validate_snapshot(default_fixture())
    assert manifest["schema_version"] == "2.0"
    assert manifest["data_kind"] == "synthetic"


@pytest.mark.parametrize("change", ["tamper", "extra", "missing", "version", "path"])
def test_rejects_invalid_snapshot_before_use(tmp_path, change):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    if change == "tamper":
        (root / "quality.json").write_text("{}")
    elif change == "extra":
        (root / "surprise.txt").write_text("extra")
    elif change == "missing":
        (root / "metrics.json").unlink()
    elif change == "version":
        manifest["schema_version"] = "99.0"
    else:
        manifest["files"]["../escape"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError):
        validate_snapshot(root)


@pytest.mark.parametrize("case", ["absent", "file-parent", "broken-link"])
def test_snapshot_root_resolution_failures_use_snapshot_error(tmp_path, case):
    root = tmp_path / "snapshot"
    if case == "file-parent":
        root.write_text("ordinary file")
        root = root / "child"
    elif case == "broken-link":
        root.symlink_to(tmp_path / "absent-target", target_is_directory=True)
    with pytest.raises(SnapshotError, match="Malformed snapshot payload"):
        validate_snapshot(root)


def test_canonical_api_snapshot_requires_unique_providers(tmp_path):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    predictions_path = root / "predictions.json"
    predictions = json.loads(predictions_path.read_text())
    for prediction in predictions:
        prediction["data_kind"] = "api"
    report_path = root / "model_report.json"
    report = json.loads(report_path.read_text())
    report["data_kind"] = "api"
    for card in report["sports"].values():
        card["data_kind"] = "api"
    report_path.write_text(json.dumps(report))
    predictions_path.write_text(json.dumps(predictions))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest.update(data_kind="api", providers=["football-data", "pandascore"])
    manifest["files"][report_path.name] = hashlib.sha256(report_path.read_bytes()).hexdigest()
    manifest["files"]["predictions.json"] = hashlib.sha256(predictions_path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    assert validate_snapshot(root)["providers"] == ["football-data", "pandascore"]

    manifest["providers"].append("football-data")
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="Duplicate provider in snapshot manifest"):
        validate_snapshot(root)


@pytest.mark.parametrize("early", [False, True])
def test_snapshot_generation_cannot_precede_observation_cutoff(tmp_path, early):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "manifest.json"
    manifest = json.loads(path.read_text())
    cutoff = datetime.fromisoformat(manifest["as_of"])
    generated = cutoff.astimezone(timezone(timedelta(hours=-4)))
    if early:
        generated -= timedelta(microseconds=1)
    manifest["generated_at"] = generated.isoformat()
    path.write_text(json.dumps(manifest))

    if early:
        with pytest.raises(SnapshotError, match="generated before its observation cutoff"):
            validate_snapshot(root)
    else:
        assert validate_snapshot(root) == manifest


@pytest.mark.parametrize("filename", ["manifest.json", "predictions.json"])
def test_deep_canonical_json_raises_snapshot_error(tmp_path, filename):
    import sys

    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    depth = sys.getrecursionlimit() + 100
    path = root / filename
    path.write_text("[" * depth + "null" + "]" * depth)
    if filename != "manifest.json":
        manifest_path = root / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["files"][filename] = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(SnapshotError, match="Malformed snapshot payload"):
        validate_snapshot(root)


@pytest.mark.parametrize("case", ["out-of-range", "array", "null"])
def test_prediction_checksum_does_not_replace_semantic_validation(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "predictions.json"
    predictions = json.loads(path.read_text())
    probabilities = predictions[0]["probabilities"]
    if case == "out-of-range":
        probabilities["a"] = 2.0
    elif case == "array":
        predictions[0]["probabilities"] = list(probabilities)
    else:
        predictions[0]["probabilities"] = None
    path.write_text(json.dumps(predictions))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["predictions.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="Prediction"):
        validate_snapshot(root)


@pytest.mark.parametrize("case", ["empty", "object", "duplicate", "missing", "boolean", "zero"])
def test_canonical_incident_records_match_the_quality_api_contract(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "incidents.json"
    incidents = json.loads(path.read_text())
    if case == "empty":
        incidents.clear()
    elif case == "object":
        incidents = incidents[0]
    elif case == "duplicate":
        incidents.append(incidents[0])
    elif case == "missing":
        del incidents[0]["incident_id"]
    else:
        incidents[0]["event_count"] = True if case == "boolean" else 0
    path.write_text(json.dumps(incidents))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if case == "empty":
        assert validate_snapshot(root) == manifest
    else:
        with pytest.raises(SnapshotError, match="canonical incident"):
            validate_snapshot(root)


@pytest.mark.parametrize("case", ["object", "missing_columns", "duplicate_tables", "invalid_column", "duplicate_columns",
                                  "blank_table_description", "blank_column_description"])
def test_canonical_catalog_has_readable_table_and_column_schemas(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "catalog.json"
    tables = json.loads(path.read_text())
    if case == "object":
        tables = tables[0]
    elif case == "missing_columns":
        del tables[0]["columns"]
    elif case == "duplicate_tables":
        tables.append(tables[0])
    elif case == "blank_table_description":
        tables[0]["description"] = " "
    elif case == "blank_column_description":
        tables[0]["columns"][0]["description"] = ""
    elif case == "invalid_column":
        tables[0]["columns"][0]["type"] = None
    else:
        tables[0]["columns"].append(tables[0]["columns"][0])
    path.write_text(json.dumps(tables))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="canonical catalog"):
        validate_snapshot(root)


@pytest.mark.parametrize("case", ["missing_column", "stale_type", "wrong_primary_key"])
def test_canonical_catalog_agrees_with_its_parquet_schema(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "catalog.json"
    tables = json.loads(path.read_text())
    matches = next(row for row in tables if row["name"] == "matches")
    if case == "missing_column":
        matches["columns"].pop()
    elif case == "stale_type":
        matches["columns"][0]["type"] = "bool"
    else:
        matches["primary_key"] = ["team_a_id"]
    path.write_text(json.dumps(tables))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="canonical catalog"):
        validate_snapshot(root)


@pytest.mark.parametrize("case", ["missing", "stale", "future_test", "same_instant"])
def test_canonical_model_report_uses_the_snapshot_clock(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    cutoff = datetime.fromisoformat(manifest["as_of"])
    path = root / "model_report.json"
    report = json.loads(path.read_text())
    if case == "missing":
        del report["available_as_of"]
    elif case == "stale":
        report["available_as_of"] = (cutoff - timedelta(microseconds=1)).isoformat()
    elif case == "future_test":
        report["sports"]["football"]["test_first_kickoff"] = (cutoff + timedelta(microseconds=1)).isoformat()
    else:
        report["available_as_of"] = cutoff.astimezone(timezone(timedelta(hours=2))).isoformat()
    path.write_text(json.dumps(report))
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if case == "same_instant":
        assert validate_snapshot(root) == manifest
    else:
        with pytest.raises(SnapshotError, match="model.*cutoff"):
            validate_snapshot(root)


@pytest.mark.parametrize("change", ["train_overlap", "test_reversed", "missing_clock", "naive", "valid_offset"])
def test_canonical_model_kickoffs_keep_partitions_in_time_order(tmp_path, change):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "model_report.json"
    report = json.loads(path.read_text())
    card = report["sports"]["football"]
    card["train_last_kickoff"] = "2025-01-01T10:00:00Z"
    card["validation_first_kickoff"] = "2025-01-01T12:00:00+01:00"
    card["test_first_kickoff"] = "2025-01-01T11:30:00Z"
    if change == "train_overlap":
        card["train_last_kickoff"] = "2025-01-01T11:00:00Z"
    elif change == "test_reversed":
        card["test_first_kickoff"] = "2025-01-01T10:59:59Z"
    elif change == "missing_clock":
        del card["validation_first_kickoff"]
    elif change == "naive":
        card["test_first_kickoff"] = "2025-01-01T11:30:00"
    path.write_text(json.dumps(report))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if change == "valid_offset":
        assert validate_snapshot(root) == manifest
    else:
        with pytest.raises(SnapshotError, match="canonical model split"):
            validate_snapshot(root)


@pytest.mark.parametrize("case", [
    "empty", "object", "sports_array", "duplicate_sport", "missing_baseline", "string_loss",
    "missing_validation", "missing_train", "boolean_train", "zero_train",
])
def test_canonical_model_report_supports_the_evaluation_views(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "model_report.json"
    report = json.loads(path.read_text())
    card = report["sports"]["football"]
    if case == "empty":
        report = {"status": "unavailable"}
    elif case == "object":
        report = [report]
    elif case == "sports_array":
        report["sports"] = []
    elif case == "duplicate_sport":
        card["sport"] = "football"
    elif case == "missing_validation":
        del card["validation"]
    elif case == "missing_train":
        del card["train_samples"]
    elif case == "boolean_train":
        card["train_samples"] = True
    elif case == "zero_train":
        card["train_samples"] = 0
    elif case == "missing_baseline":
        del card["test"]["frequency_baseline"]
    else:
        card["test"]["model"]["log_loss"] = "1.5"
    path.write_text(json.dumps(report))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if case == "empty":
        assert validate_snapshot(root) == manifest
    else:
        with pytest.raises(SnapshotError, match="canonical model"):
            validate_snapshot(root)


@pytest.mark.parametrize("level", ["report", "football"])
def test_model_report_cannot_relabel_synthetic_evidence_as_api(tmp_path, level):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "model_report.json"
    report = json.loads(path.read_text())
    target = report if level == "report" else report["sports"][level]
    target["data_kind"] = "api"
    path.write_text(json.dumps(report))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="model.*data kind"):
        validate_snapshot(root)


@pytest.mark.parametrize("role", ["model", "frequency_baseline"])
def test_accuracy_requires_a_whole_number_of_correct_predictions(tmp_path, role):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "model_report.json"
    report = json.loads(path.read_text())
    comparison = report["sports"]["football"]["validation"]
    for metrics in comparison.values():
        metrics.update(samples=3, accuracy=2 / 3)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    for accuracy in (2 / 3, 0.5):
        comparison[role]["accuracy"] = accuracy
        path.write_text(json.dumps(report))
        manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest))
        if accuracy == 0.5:
            with pytest.raises(SnapshotError, match="accuracy"):
                validate_snapshot(root)
        else:
            assert validate_snapshot(root) == manifest


@pytest.mark.parametrize("role", ["model", "frequency_baseline"])
@pytest.mark.parametrize("value", [2.0, 2.01])
def test_multiclass_brier_bound_for_one_hot_outcomes(tmp_path, role, value):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "model_report.json"
    report = json.loads(path.read_text())
    report["sports"]["football"]["test"][role]["multiclass_brier"] = value
    path.write_text(json.dumps(report))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if value == 2:
        assert validate_snapshot(root) == manifest
    else:
        with pytest.raises(SnapshotError, match="multiclass_brier"):
            validate_snapshot(root)


@pytest.mark.parametrize("split", ["test", "validation"])
def test_canonical_model_comparison_requires_matching_sample_counts(tmp_path, split):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "model_report.json"
    report = json.loads(path.read_text())
    report["sports"]["football"][split]["frequency_baseline"]["samples"] += 1
    path.write_text(json.dumps(report))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="canonical model comparison sample counts"):
        validate_snapshot(root)


@pytest.mark.parametrize("lineage", [
    {"source": "bronze_events"},
    [None],
    [{"source": "bronze_events", "target": "matches", "transformation": " "}],
    [{"source": "bronze_events", "target": 7, "transformation": "validated revisions"}],
    [{"source": "missing", "target": "matches", "transformation": "revisions"}],
    [{"source": "matches", "target": "missing", "transformation": "aggregation"}],
    [{"source": "matches", "target": "matches", "transformation": "self"}],
    [{"source": "matches", "target": "team_stats", "transformation": name}
     for name in ("wins", "losses")],
    [{"source": "matches", "target": "team_stats", "transformation": "aggregation"},
     {"source": "team_stats", "target": "predictions", "transformation": "features"},
     {"source": "predictions", "target": "matches", "transformation": "feedback"}],
])
def test_resealed_canonical_lineage_requires_complete_edges(tmp_path, lineage):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "lineage.json"
    path.write_text(json.dumps(lineage))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="Invalid canonical lineage"):
        validate_snapshot(root)


@pytest.mark.parametrize("change", [
    {"summary": {}},
    {"summary": {"valid_events": 3, "quarantined": True, "last_run_status": "succeeded"}},
    {"summary": {"valid_events": -1, "quarantined": 0, "last_run_status": "succeeded"}},
    {"summary": {"valid_events": 1, "quarantined": 0, "last_run_status": " "}},
    {"checks": [{"rule": "identity", "table": "bronze_events", "passed": "3", "failed": 0, "severity": "warning"}]},
])
def test_resealed_canonical_quality_still_needs_typed_counts(tmp_path, change):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "quality.json"
    quality = json.loads(path.read_text())
    path.write_text(json.dumps({**quality, **change}))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="Invalid canonical quality"):
        validate_snapshot(root)


def test_quality_counts_valid_events_once_across_failure_groups(tmp_path):
    from arena_copilot.snapshot import _validate_quality

    checks = [dict(rule=reason, table="bronze_events", severity="warning", passed=7, failed=number)
              for reason, number in (("schema", 1), ("revision", 2))]
    summary = dict(valid_events=7, quarantined=3, last_run_status="succeeded")
    path = tmp_path / "quality.json"
    path.write_text(json.dumps(dict(summary=summary, checks=checks)))
    _validate_quality(tmp_path)
    checks[0]["failed"] = 0
    summary["quarantined"] = 2
    path.write_text(json.dumps(dict(summary=summary, checks=checks)))
    with pytest.raises(SnapshotError, match="failure group"):
        _validate_quality(tmp_path)


@pytest.mark.parametrize("case", ["missing", "total", "passed", "duplicate", "failed", "running", "scope", "severity"])
def test_quality_summary_reconciles_with_failure_groups(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "quality.json"
    quality = json.loads(path.read_text())
    checks = quality["checks"]
    if case == "scope":
        checks[0]["table"] = "matches"
    elif case == "severity":
        checks[0]["severity"] = "unknown"
    elif case in ("failed", "running"):
        quality["summary"]["last_run_status"] = case
    elif case == "missing":
        checks.clear()
    elif case == "total":
        quality["summary"]["quarantined"] += 1
    elif case == "passed":
        checks[0]["passed"] += 1
    else:
        checks.append(checks[0].copy())
        quality["summary"]["quarantined"] += checks[0]["failed"]
    path.write_text(json.dumps(quality))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="Invalid canonical quality"):
        validate_snapshot(root)


@pytest.mark.parametrize("case", ["object", "duplicate", "formula", "table", "name"])
def test_resealed_metric_definitions_must_match_the_catalog(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "metrics.json"
    metrics = json.loads(path.read_text())
    if case == "object":
        metrics = {}
    elif case == "duplicate":
        metrics.append(metrics[0])
    else:
        metrics[0][case] = "unknown_table" if case == "table" else " "
    path.write_text(json.dumps(metrics))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="canonical metric"):
        validate_snapshot(root)


@pytest.mark.parametrize("field, value", [
    ("historical_matches_a", 2), ("historical_matches_b", 3.5),
    ("recent_form_a", True), ("recent_form_b", 1.01),
    ("elo_a", None), ("elo_b", "1500"),
])
def test_canonical_forecasts_check_scaled_logistic_features(tmp_path, field, value):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "predictions.json"
    forecasts = json.loads(path.read_text())
    forecasts[0]["evidence"][field] = value
    path.write_text(json.dumps(forecasts))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="Prediction feature"):
        validate_snapshot(root)


@pytest.mark.parametrize("sport, count, form, valid", [
    ("football", 3, 1 / 6, True),
    ("football", 3, 0.25, False),
    ("football", 4, 0.375, True),
    ("football", 10, 0.05, False),
    ("valorant", 3, 1 / 3, True),
    ("valorant", 3, 0.5, False),
    ("valorant", 6, 0.2, True),
])
def test_form_uses_at_most_five_results_and_only_football_draws(tmp_path, sport, count, form, valid):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "predictions.json"
    forecasts = json.loads(path.read_text())
    forecast = next(row for row in forecasts if row["sport"] == sport)
    forecast["evidence"].update(historical_matches_b=count, recent_form_b=form)
    path.write_text(json.dumps(forecasts))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if valid:
        validate_snapshot(root)
    else:
        with pytest.raises(SnapshotError, match="recent form"):
            validate_snapshot(root)


@pytest.mark.parametrize("model", [None, "", "   ", 7])
def test_canonical_forecasts_require_model_provenance(tmp_path, model):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "predictions.json"
    forecasts = json.loads(path.read_text())
    forecasts[0]["model"] = model
    path.write_text(json.dumps(forecasts))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["predictions.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="Prediction model must be a nonblank string"):
        validate_snapshot(root)


@pytest.mark.parametrize("case", ["identical", "conflicting", "object", "distinct", "empty"])
def test_prediction_set_matches_snapshot_contract(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "predictions.json"
    predictions = json.loads(path.read_text())
    if case == "object":
        predictions = {}
    elif case == "empty":
        predictions = []
    elif case in ("identical", "conflicting"):
        duplicate = dict(predictions[0])
        if case == "conflicting":
            original_a = duplicate["probabilities"]["a"]
            duplicate["probabilities"] = dict.fromkeys(duplicate["probabilities"], 0)
            duplicate["probabilities"]["a" if original_a != 1 else "b"] = 1
        predictions.append(duplicate)
    else:
        predictions = list(reversed(predictions))
    path.write_text(json.dumps(predictions))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["predictions.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))

    if case in ("distinct", "empty"):
        assert validate_snapshot(root)["schema_version"] == "2.0"
    else:
        with pytest.raises(SnapshotError, match="Duplicate prediction|Predictions must be an array"):
            validate_snapshot(root)


@pytest.mark.parametrize("separator", [".", ","])
def test_forecast_does_not_round_future_evidence_down_to_the_cutoff(tmp_path, separator):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "predictions.json"
    forecasts = json.loads(path.read_text())
    forecast = forecasts[0]
    cutoff = datetime.fromisoformat(forecast["as_of"]).strftime("%Y-%m-%dT%H:%M:%S.%f")
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    for suffix in ("000", "001"):
        forecast["evidence"]["latest_result_used"] = cutoff.replace(".", separator) + suffix + "Z"
        path.write_text(json.dumps(forecasts))
        manifest["files"]["predictions.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest))
        if suffix == "000":
            validate_snapshot(root)
        else:
            with pytest.raises(SnapshotError, match="microsecond"):
                validate_snapshot(root)


def test_forecast_does_not_ignore_a_fractional_offset_after_the_cutoff(tmp_path):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "predictions.json"
    forecasts = json.loads(path.read_text())
    cutoff = datetime.fromisoformat(forecasts[0]["as_of"]).astimezone(timezone.utc)
    forecasts[0]["evidence"]["latest_result_used"] = cutoff.replace(tzinfo=None).isoformat() + "-00:00:00.000001"
    path.write_text(json.dumps(forecasts))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["predictions.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="fractional UTC offset"):
        validate_snapshot(root)


@pytest.mark.parametrize("case", ["different cutoff", "future result", "equivalent cutoff", "no result"])
def test_prediction_evidence_respects_its_cutoff(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "predictions.json"
    predictions = json.loads(path.read_text())
    forecast = predictions[0]
    cutoff = datetime.fromisoformat(forecast["as_of"])
    evidence = forecast["evidence"]
    if case == "different cutoff":
        evidence["feature_cutoff"] = (cutoff - timedelta(microseconds=1)).isoformat()
    elif case == "future result":
        evidence["latest_result_used"] = (cutoff + timedelta(microseconds=1)).isoformat()
    elif case == "equivalent cutoff":
        evidence["feature_cutoff"] = cutoff.astimezone(timezone(timedelta(hours=-4))).isoformat()
    else:
        evidence["latest_result_used"] = None
    path.write_text(json.dumps(predictions))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["predictions.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))

    if case in ("different cutoff", "future result"):
        with pytest.raises(SnapshotError, match="Prediction feature evidence"):
            validate_snapshot(root)
    else:
        assert validate_snapshot(root)["dataset_version"] == manifest["dataset_version"]


@pytest.mark.parametrize("case", ["swapped teams", "missing team", "different kickoff", "equivalent kickoff"])
def test_forecast_names_and_kickoff_agree_with_canonical_match(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "predictions.json"
    forecasts = json.loads(path.read_text())
    forecast = forecasts[0]
    kickoff = datetime.fromisoformat(forecast["start_time"])
    if case == "swapped teams":
        forecast["team_a"], forecast["team_b"] = forecast["team_b"], forecast["team_a"]
    elif case == "missing team":
        del forecast["team_a"]
    elif case == "different kickoff":
        forecast["start_time"] = (kickoff + timedelta(minutes=5)).isoformat()
    else:
        forecast["start_time"] = kickoff.astimezone(timezone(timedelta(hours=2))).isoformat()
    path.write_text(json.dumps(forecasts))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["predictions.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if case == "equivalent kickoff":
        assert validate_snapshot(root)["schema_version"] == "2.0"
    else:
        with pytest.raises(SnapshotError, match="Prediction teams or kickoff"):
            validate_snapshot(root)


@pytest.mark.parametrize("case", [
    "valid", "oversized", "partial", "duplicate_revision", "future_observation", "status", "negative", "missing", "teams", "competition",
    "blank_competition", "blank_name", "blank_id", "swapped", "replacement", "renamed",
    "invalid_football_length", "invalid_scheduled_length", "missing_length",
])
def test_match_history_validates_revision_identity_and_observation(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    name = "gold/match_history.parquet"
    path = root / name
    table = pq.read_table(path)
    rows = table.to_pylist()
    result = next(row for row in rows if row["status"] == "finished")
    if case == "status":
        result.update(status="unknown", completed_at=None)
    elif case == "invalid_football_length":
        next(row for row in rows if row["sport"] == "football")["best_of"] = 0
    elif case == "invalid_scheduled_length":
        result.update(status="scheduled", completed_at=None, score_a=None, score_b=None, best_of=10)
    elif case == "missing_length":
        next(row for row in rows if row["sport"] == "football")["best_of"] = None
    elif case == "oversized":
        next(row for row in rows if row["sport"] == "football" and row["status"] == "finished")["score_b"] = 51
    elif case == "partial":
        result.update(status="running", completed_at=None, score_a=51, score_b=None)
    elif case == "negative":
        result["score_a"] = -1
    elif case == "missing":
        result["score_b"] = None
    elif case == "teams":
        result["team_b_id"] = result["team_a_id"]
    elif case == "competition":
        result["competition"] = ""
    elif case == "blank_competition":
        result["competition"] = " "
    elif case == "blank_name":
        result["team_a"] = "\t"
    elif case == "blank_id":
        result["team_b_id"] = " "
    elif case == "swapped":
        result["team_a_id"], result["team_b_id"] = result["team_b_id"], result["team_a_id"]
    elif case == "replacement":
        result["team_a_id"] = "another-club"
    elif case == "renamed":
        result["team_a"] = "Previous club name"
    elif case == "duplicate_revision":
        rows.append(dict(rows[0]))
    elif case == "future_observation":
        rows[0]["observed_at"] = "2099-01-01T00:00:00Z"
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if case in ("valid", "renamed"):
        assert validate_snapshot(root) == manifest
    else:
        with pytest.raises(SnapshotError, match="match history"):
            validate_snapshot(root)


@pytest.mark.parametrize(("length", "scores"), [(3, (2, 1)), (2, (2, 1)), (3, (2, 2)), (5, (2, 0))])
def test_match_history_checks_the_series_result_of_each_revision(tmp_path, length, scores):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    name = "gold/match_history.parquet"
    path = root / name
    table = pq.read_table(path)
    rows = table.to_pylist()
    result = next(row for row in rows if row["sport"] == "valorant" and row["status"] == "finished")
    result.update(best_of=length, score_a=scores[0], score_b=scores[1])
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if length == 3 and scores == (2, 1):
        assert validate_snapshot(root) == manifest
    else:
        with pytest.raises(SnapshotError, match="match history"):
            validate_snapshot(root)


@pytest.mark.parametrize("case", ["missing", "at_kickoff", "after_observation", "unfinished", "offset"])
def test_match_history_completion_is_known_at_observation(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    name = "gold/match_history.parquet"
    path = root / name
    table = pq.read_table(path)
    rows = table.to_pylist()
    finished = next(row for row in rows if row["status"] == "finished")
    observed = datetime.fromisoformat(finished["observed_at"])
    if case == "missing":
        finished["completed_at"] = None
    elif case == "at_kickoff":
        finished["completed_at"] = finished["start_time"]
    elif case == "after_observation":
        finished["completed_at"] = (observed + timedelta(microseconds=1)).isoformat()
    elif case == "unfinished":
        finished["status"] = "running"
    else:
        finished["completed_at"] = observed.astimezone(timezone(timedelta(hours=2))).isoformat()
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if case == "offset":
        assert validate_snapshot(root) == manifest
    else:
        with pytest.raises(SnapshotError, match="match history completion"):
            validate_snapshot(root)


@pytest.mark.parametrize("kickoff", [None, "invalid", "2025-01-01T12:00:00"])
def test_unfinished_history_requires_a_timezone_aware_kickoff(tmp_path, kickoff):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    name = "gold/match_history.parquet"
    path = root / name
    table = pq.read_table(path)
    rows = table.to_pylist()
    next(row for row in rows if row["status"] != "finished")["start_time"] = kickoff
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="match history kickoff"):
        validate_snapshot(root)


@pytest.mark.parametrize("clock_order", ["backwards", "equal", "increasing"])
def test_match_history_clock_increases_with_revision(tmp_path, clock_order):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    name = "gold/match_history.parquet"
    path = root / name
    table = pq.read_table(path)
    rows = table.to_pylist()
    cutoff = datetime.fromisoformat(json.loads((root / "manifest.json").read_text())["as_of"])
    match_id = next(row["match_id"] for row in rows if row["revision"] == 2
                    and datetime.fromisoformat(row["observed_at"]) < cutoff)
    versions = sorted((row for row in rows if row["match_id"] == match_id), key=lambda row: row["revision"])
    first, second = versions[:2]
    # Move the first observation later so each result is still known when observed.
    if clock_order == "backwards":
        first["observed_at"] = (datetime.fromisoformat(second["observed_at"]) + timedelta(microseconds=1)).isoformat()
    elif clock_order == "equal":
        first["observed_at"] = second["observed_at"]
    # Physical row order does not determine the timeline.
    pq.write_table(pa.Table.from_pylist(list(reversed(rows)), schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if clock_order == "increasing":
        assert validate_snapshot(root) == manifest
    else:
        with pytest.raises(SnapshotError, match="match history observations must increase"):
            validate_snapshot(root)


@pytest.mark.parametrize(("case", "error"), [
    ("identical", "Duplicate canonical match identity"),
    ("conflicting", "Duplicate canonical match identity"),
    ("empty", "Invalid canonical match identity"),
    ("whitespace", "Invalid canonical match identity"),
    ("distinct", None),
])
def test_canonical_match_identity_is_nonempty_and_unique(tmp_path, case, error):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/matches.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    extra = dict(rows[0])
    if case == "conflicting":
        extra["team_b"] = "Another synthetic team"
    elif case == "empty":
        extra["match_id"] = ""
    elif case == "whitespace":
        extra["match_id"] = " \t\u00a0"
        extra.update(status="scheduled", score_a=None, score_b=None, completed_at=None)
    elif case == "distinct":
        extra["match_id"] = "separate-canonical-match"
        extra.update(status="scheduled", score_a=None, score_b=None, completed_at=None)
    rows.append(extra)
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/matches.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if error is None:
        assert validate_snapshot(root)["schema_version"] == "2.0"
    else:
        with pytest.raises(SnapshotError, match=error):
            validate_snapshot(root)


@pytest.mark.parametrize(("case", "error"), [
    ("duplicate", "Duplicate team statistics identity"),
    ("empty", "Invalid team statistics identity"),
    ("cross-sport", None),
])
def test_team_statistics_use_a_unique_sport_and_team_id(tmp_path, case, error):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/team_stats.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    extra = dict(next(row for row in rows if row["draws"] == 0))
    if case == "empty":
        extra["team_id"] = ""
    if case == "cross-sport":
        other = next(row for row in rows if row["sport"] != extra["sport"])
        original_id = other["team_id"]
        other["team_id"] = extra["team_id"]
        # Keep every revision consistent with its canonical match.
        for filename in ("matches.parquet", "match_history.parquet"):
            source = root / "gold" / filename
            source_table = pq.read_table(source)
            matches = source_table.to_pylist()
            for match in matches:
                if match["sport"] == other["sport"]:
                    for field in ("team_a_id", "team_b_id"):
                        if match[field] == original_id:
                            match[field] = other["team_id"]
            pq.write_table(pa.Table.from_pylist(matches, schema=source_table.schema), source)
    else:
        rows.append(extra)
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/team_stats.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    if case == "cross-sport":
        for name in ("gold/matches.parquet", "gold/match_history.parquet"):
            manifest["files"][name] = hashlib.sha256((root / name).read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))

    if error is None:
        assert validate_snapshot(root)["schema_version"] == "2.0"
    else:
        with pytest.raises(SnapshotError, match=error):
            validate_snapshot(root)


@pytest.mark.parametrize("case", ["missing", "null", "invalid", "naive", "stale", "future", "equivalent"])
def test_team_statistics_last_match_is_latest_canonical_completion(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/team_stats.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    completed = datetime.fromisoformat(rows[0]["last_match_at"].replace("Z", "+00:00"))
    if case == "missing":
        table = table.drop(["last_match_at"])
    else:
        rows[0]["last_match_at"] = {
            "null": None, "invalid": "not-a-time", "naive": completed.replace(tzinfo=None).isoformat(),
            "stale": (completed - timedelta(seconds=1)).isoformat(),
            "future": (completed + timedelta(days=3650)).isoformat(),
            "equivalent": completed.astimezone(timezone(timedelta(hours=2))).isoformat(),
        }[case]
        table = pa.Table.from_pylist(rows, schema=table.schema)
    pq.write_table(table, path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/team_stats.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if case == "equivalent":
        assert validate_snapshot(root)["schema_version"] == "2.0"
    else:
        with pytest.raises(SnapshotError):
            validate_snapshot(root)


@pytest.mark.parametrize("case", ["wrong", "renamed", "stale", "tied"])
def test_team_statistics_name_tracks_latest_canonical_observation(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    team_path = root / "gold/team_stats.parquet"
    match_path = root / "gold/matches.parquet"
    team_table, match_table = pq.read_table(team_path), pq.read_table(match_path)
    teams, matches = team_table.to_pylist(), match_table.to_pylist()
    team = teams[0]
    if case == "wrong":
        team["team_name"] = "Unrelated team"
    else:
        appearances = [(m, side) for m in matches if m["sport"] == team["sport"]
                       for side in ("a", "b") if m[f"team_{side}_id"] == team["team_id"]]
        appearances.sort(key=lambda item: (datetime.fromisoformat(item[0]["observed_at"]), item[0]["match_id"]))
        latest, side = appearances[-1]
        latest[f"team_{side}"] = "Updated team"
        if case == "tied":
            other, other_side = appearances[-2]
            other["observed_at"] = latest["observed_at"]
            chosen, chosen_side = max(((latest, side), (other, other_side)), key=lambda item: item[0]["match_id"])
            chosen[f"team_{chosen_side}"] = "Updated team"
        if case in ("renamed", "tied"):
            team["team_name"] = "Updated team"
        # Different offsets still identify the latest observation.
        instant = datetime.fromisoformat(latest["observed_at"])
        latest["observed_at"] = instant.astimezone(timezone(timedelta(hours=-4))).isoformat()
    pq.write_table(pa.Table.from_pylist(teams, schema=team_table.schema), team_path)
    pq.write_table(pa.Table.from_pylist(matches, schema=match_table.schema), match_path)
    prediction_path = root / "predictions.json"
    forecasts = json.loads(prediction_path.read_text())
    by_id = {match["match_id"]: match for match in matches}
    for forecast in forecasts:
        match = by_id[forecast["match_id"]]
        forecast["team_a"], forecast["team_b"] = match["team_a"], match["team_b"]
    prediction_path.write_text(json.dumps(forecasts))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    for name in ("gold/team_stats.parquet", "gold/matches.parquet", "predictions.json"):
        manifest["files"][name] = hashlib.sha256((root / name).read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if case in ("wrong", "stale"):
        with pytest.raises(SnapshotError, match="Team statistics names"):
            validate_snapshot(root)
    else:
        assert validate_snapshot(root)["schema_version"] == "2.0"


@pytest.mark.parametrize(("field", "value"), [
    ("team_name", ""),
    ("matches", 0),
    ("wins", -1),
    ("losses", None),
    ("draws", 1000),
    ("score_for", -1),
    ("score_against", None),
    ("win_rate", "wrong fraction"),
    ("win_rate", float("nan")),
])
def test_team_statistics_reject_inconsistent_aggregates(tmp_path, field, value):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/team_stats.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    if value == "wrong fraction":
        value = 0.0 if rows[0]["win_rate"] > 0.5 else 1.0
    rows[0][field] = value
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/team_stats.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(SnapshotError, match="Invalid team statistics values"):
        validate_snapshot(root)


@pytest.mark.parametrize("sport", ["football", "valorant"])
def test_team_statistics_only_allow_draws_in_football(tmp_path, sport):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/team_stats.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    if sport == "football":
        assert any(row["sport"] == "football" and row["draws"] > 0 for row in rows)
    else:
        rows.append(dict(rows[0], sport=sport, team_id="draw-control",
                         matches=1, wins=0, draws=1, losses=0, win_rate=0.0, score_for=0, score_against=0))
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/team_stats.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))

    if sport == "football":
        assert validate_snapshot(root)["schema_version"] == "2.0"
    else:
        with pytest.raises(SnapshotError, match="Invalid team statistics values"):
            validate_snapshot(root)


def test_team_statistics_require_both_score_columns(tmp_path):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/team_stats.parquet"
    pq.write_table(pq.read_table(path).drop_columns(["score_for"]), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/team_stats.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(SnapshotError, match="Invalid team_stats table schema"):
        validate_snapshot(root)


@pytest.mark.parametrize("change", ["score", "missing team", "extra team"])
def test_team_scores_reconcile_to_completed_matches(tmp_path, change):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/team_stats.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    if change == "score":
        rows[0]["score_for"] += 1
    elif change == "missing team":
        rows.pop()
    else:
        rows.append(dict(rows[0], team_id="not-in-completed-matches"))
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/team_stats.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(SnapshotError, match="Team statistics disagree with canonical match totals"):
        validate_snapshot(root)


@pytest.mark.parametrize("change", ["extra match", "football draw", "valorant win"])
def test_team_outcomes_reconcile_to_completed_matches(tmp_path, change):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/team_stats.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    if change == "extra match":
        team = rows[0]
        team["matches"] += 1
    elif change == "football draw":
        team = next(row for row in rows if row["sport"] == "football" and row["draws"] > 0)
        team["draws"] -= 1
    else:
        team = next(row for row in rows if row["sport"] == "valorant" and row["wins"] > 0)
        team["wins"] -= 1
    team["losses"] += 1
    team["win_rate"] = team["wins"] / team["matches"]
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/team_stats.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(SnapshotError, match="Team statistics disagree with canonical match totals"):
        validate_snapshot(root)


@pytest.mark.parametrize("case", ["same id", "missing name", "empty id", "blank name", "shared display name"])
def test_canonical_match_requires_two_identified_teams(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/matches.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    match = next(row for row in rows if row["status"] == "finished")
    if case == "same id":
        match["team_b_id"] = match["team_a_id"]
    elif case == "missing name":
        match["team_a"] = None
    elif case == "empty id":
        match["team_b_id"] = ""
    elif case == "blank name":
        match["team_a"] = " "
    else:
        match["team_b"] = match["team_a"]
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/matches.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if case == "shared display name":
        assert validate_snapshot(root)["schema_version"] == "2.0"
    else:
        with pytest.raises(SnapshotError, match="Invalid canonical match teams"):
            validate_snapshot(root)


@pytest.mark.parametrize(("score", "valid"), [(None, False), (-1, False), (51, False), (0, True)])
def test_finished_match_scores_are_usable(tmp_path, score, valid):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/matches.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    match = next(row for row in rows if row["status"] == "finished" and row["sport"] == "football"
                 and (not valid or row["score_a"] == score))
    match["score_a"] = score
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/matches.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if valid:
        assert validate_snapshot(root)["schema_version"] == "2.0"
    else:
        with pytest.raises(SnapshotError, match="Invalid canonical match score"):
            validate_snapshot(root)


@pytest.mark.parametrize("best_of", [None, 0, 2, 9, 11])
def test_finished_valorant_requires_a_score_consistent_with_best_of(tmp_path, best_of):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/matches.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    match = next(row for row in rows if row["status"] == "finished"
                 and row["sport"] == "valorant" and row["best_of"] == 3)
    match["best_of"] = best_of
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/matches.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(SnapshotError, match="Invalid completed VALORANT series score"):
        validate_snapshot(root)


@pytest.mark.parametrize("case", ["missing", "at-kickoff", "after-observation", "scheduled", "equivalent-offset"])
def test_canonical_match_completion_has_a_valid_observation_cutoff(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/matches.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    match = next(row for row in rows if row["status"] == ("scheduled" if case == "scheduled" else "finished"))
    if case == "missing":
        match["completed_at"] = None
    elif case in ("at-kickoff", "scheduled"):
        match["completed_at"] = match["start_time"]
    elif case == "after-observation":
        match["observed_at"] = match["start_time"]
    elif case == "equivalent-offset":
        completion = datetime.fromisoformat(match["completed_at"])
        match["observed_at"] = completion.astimezone(timezone(timedelta(hours=2))).isoformat()
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/matches.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if case == "equivalent-offset":
        assert validate_snapshot(root)["schema_version"] == "2.0"
    else:
        with pytest.raises(SnapshotError, match="Invalid canonical match completion"):
            validate_snapshot(root)


@pytest.mark.parametrize(("status", "case"), [
    ("finished", "future"), ("scheduled", "future"), ("scheduled", "missing"),
    ("scheduled", "naive"), ("scheduled", "same-cutoff"),
])
def test_canonical_observation_respects_snapshot_cutoff(tmp_path, status, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    cutoff = datetime.fromisoformat(manifest["as_of"])
    path = root / "gold/matches.parquet"
    table = pq.read_table(path)
    rows = table.to_pylist()
    row = next(item for item in rows if item["status"] == status)
    if case == "future":
        row["observed_at"] = (cutoff + timedelta(seconds=1)).isoformat()
    elif case == "missing":
        row["observed_at"] = None
    elif case == "naive":
        row["observed_at"] = cutoff.replace(tzinfo=None).isoformat()
    else:
        row["observed_at"] = cutoff.astimezone(timezone(timedelta(hours=2))).isoformat()
    pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    manifest["files"]["gold/matches.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if case == "same-cutoff":
        assert validate_snapshot(root)["schema_version"] == "2.0"
    else:
        with pytest.raises(SnapshotError, match="Invalid canonical match observation|timezone-aware"):
            validate_snapshot(root)


@pytest.mark.parametrize(("field", "value"), [
    ("kickoff", None), ("forecast_cutoff", None), ("forecast_kickoff", 0),
    ("kickoff", "0001-01-01T00:00:00+01:00"),
    ("forecast_cutoff", "9999-12-31T23:59:59-01:00"),
])
def test_unusable_timestamps_raise_snapshot_error(tmp_path, field, value):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    if field == "kickoff":
        name = "gold/matches.parquet"
        path = root / name
        table = pq.read_table(path)
        rows = table.to_pylist()
        row = next(item for item in rows if item["status"] == "scheduled")
        row["start_time"] = value
        pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    else:
        name = "predictions.json"
        path = root / name
        rows = json.loads(path.read_text())
        rows[0]["as_of" if field == "forecast_cutoff" else "start_time"] = value
        path.write_text(json.dumps(rows))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))

    with pytest.raises(SnapshotError, match="Snapshot timestamps"):
        validate_snapshot(root)


def test_tool_sql_injection_and_write_requests_are_rejected():
    tools = Tools(default_fixture())
    assert tools.call("get_team_stats", {"team_name": "' OR 1=1 --"})["rows"] == []
    with pytest.raises(ValueError):
        tools.call("run_sql", {"sql": "DROP TABLE matches"})
    with pytest.raises(ValueError):
        tools.call("get_team_stats", {"sql": "SELECT *"})


def test_team_measures_are_separated_by_sport():
    tools = Tools(default_fixture())
    rows = tools.call("get_team_stats", {"sport": "valorant"})["rows"]
    assert rows and all(r["sport"] == "valorant" and r["draws"] == 0 for r in rows)
    assert all(r["wins"] + r["draws"] + r["losses"] == r["matches"] for r in rows)


def test_api_evidence_trace_feedback_and_error_status(tmp_path, monkeypatch):
    agent = Copilot(default_fixture(), tmp_path)
    with TestClient(create_app(agent)) as client:
        assert client.get("/health").json()["snapshot_verified"]
        response = client.post("/chat", json={"question": "VALORANT team win rates", "mode": "evidence"})
        assert response.status_code == 200
        answer = response.json()
        assert answer["mode"] == "evidence" and answer["model"] is None
        assert answer["citations"] and answer["metrics"]["tool_calls"] <= 6
        assert client.post("/feedback", json={"trace_id": answer["trace_id"], "rating": 1}).status_code == 200
        assert client.post("/feedback", json={"trace_id": "0" * 32, "rating": 1}).status_code == 400
        def unavailable(*args, **kwargs):
            raise ModelUnavailable("Ollama unavailable")
        monkeypatch.setattr(agent, "_chat", unavailable)
        assert client.post("/chat", json={"question": "Show team stats"}).status_code == 503


def test_six_tool_limit_is_enforced(tmp_path, monkeypatch):
    agent = Copilot(default_fixture(), tmp_path)
    def malicious(*args, **kwargs):
        return {"message": {"role": "assistant", "tool_calls": [
            {"function": {"name": "get_catalog", "arguments": {}}} for _ in range(7)]}}
    monkeypatch.setattr(agent, "_chat", malicious)
    response = agent.ask("Inspect data", "ollama")
    assert response["abstained"]
    assert response["metrics"]["tool_calls"] == 0


def test_invalid_citation_is_not_returned(tmp_path, monkeypatch):
    agent = Copilot(default_fixture(), tmp_path)
    def model(*args, **kwargs):
        if kwargs.get("output_schema"):
            return {"message": {"content": json.dumps(dict(answer="Made-up result", citation_ids=["private.csv"], abstained=False))}}
        return {"message": {"role": "assistant", "content": "draft"}}
    monkeypatch.setattr(agent, "_chat", model)
    response = agent.ask("Explain predictions")
    assert response["abstained"] and not response["citations"]


def test_explicit_match_prediction_is_read_before_one_generation(tmp_path, monkeypatch):
    agent = Copilot(default_fixture(), tmp_path)
    prediction = agent.tools.read_json("predictions.json")[-1]
    calls = []
    def model(messages, **kwargs):
        calls.append(kwargs)
        assert kwargs.get("output_schema") and not kwargs.get("tools")
        assert prediction["match_id"] in messages[0]["content"]
        assert str(prediction["probabilities"]["a"]) in messages[0]["content"]
        return {"message": {"content": json.dumps(dict(answer="Stored synthetic model probabilities.",
                citation_ids=["predictions.json"], abstained=False))}}
    monkeypatch.setattr(agent, "_chat", model)
    response = agent.ask(f"What is the prediction for {prediction['match_id']}?")
    assert len(calls) == response["metrics"]["tool_calls"] == 1
    assert response["tool_results"][0]["rows"] == [prediction]
    assert not response["abstained"]


def test_unknown_prediction_abstains_without_inference(tmp_path, monkeypatch):
    agent = Copilot(default_fixture(), tmp_path)
    def must_not_run(*args, **kwargs):
        raise AssertionError("Unknown stored forecast must not trigger speculative inference")
    monkeypatch.setattr(agent, "_chat", must_not_run)
    response = agent.ask("Predict synthetic:valorant:999999")
    assert response["abstained"] and response["metrics"]["generated_tokens"] == 0
    assert response["tool_results"][0]["rows"] == []


@pytest.mark.parametrize("case", ["missing", "null", "empty", "blank", "unicode"])
def test_snapshot_requires_usable_competition_metadata(tmp_path, case):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "gold/matches.parquet"
    table = pq.read_table(path)
    if case == "missing":
        table = table.drop(["competition"])
    else:
        rows = table.to_pylist()
        rows[0]["competition"] = {"null": None, "empty": "", "blank": " ", "unicode": "Coupe d’Été 東京"}[case]
        table = pa.Table.from_pylist(rows, schema=table.schema)
    pq.write_table(table, path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"]["gold/matches.parquet"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if case == "unicode":
        assert validate_snapshot(root)["schema_version"] == "2.0"
    else:
        with pytest.raises(SnapshotError):
            validate_snapshot(root)


@pytest.mark.parametrize(("body", "valid"), [
    (b"", False),
    (b" \n\t", False),
    (b"Heading\n\xff", False),
    ("Evidence\nÉquipe\n".encode("utf-8"), True),
])
@pytest.mark.parametrize("filename", ["notes.md", ".md"])
def test_snapshot_documents_can_be_read_by_retrieval(tmp_path, body, valid, filename):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    document = root / "docs" / filename
    document.write_bytes(body)
    assert document in (root / "docs").glob("*.md")
    name = document.relative_to(root).as_posix()
    manifest["files"][name] = hashlib.sha256(body).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    if valid:
        assert validate_snapshot(root)["files"][name] == manifest["files"][name]
    else:
        with pytest.raises(SnapshotError, match="Unusable snapshot document"):
            validate_snapshot(root)


def test_snapshot_rejects_directory_matched_by_retrieval(tmp_path):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    (root / "docs" / "archive.md").mkdir()
    with pytest.raises(SnapshotError, match="Unusable snapshot document"):
        validate_snapshot(root)


def test_snapshot_needs_at_least_one_document_retrieval_can_index(tmp_path):
    root = tmp_path / 'snapshot'
    shutil.copytree(default_fixture(), root)
    manifest_path = root / 'manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    nested = root / 'docs' / 'nested'
    nested.mkdir()
    for document in (root / 'docs').glob('*.md'):
        checksum = manifest['files'].pop(document.relative_to(root).as_posix())
        target = nested / document.name
        document.rename(target)
        manifest['files'][target.relative_to(root).as_posix()] = checksum
    manifest_path.write_text(json.dumps(manifest), encoding='utf-8')

    with pytest.raises(SnapshotError, match='Required snapshot payload is missing'):
        validate_snapshot(root)


@pytest.mark.parametrize('level', ['manifest', 'files'])
def test_snapshot_manifest_cannot_describe_the_same_key_twice(tmp_path, level):
    root = tmp_path / 'snapshot'
    shutil.copytree(default_fixture(), root)
    path = root / 'manifest.json'
    manifest = json.loads(path.read_text(encoding='utf-8'))
    text = json.dumps(manifest)
    if level == 'manifest':
        text = '{"schema_version":"2.0",' + text[1:]
    else:
        name, checksum = next(iter(manifest['files'].items()))
        entry = json.dumps({name: checksum})[1:-1]
        text = text.replace('"files": {', f'"files": {{{entry},', 1)
    path.write_text(text, encoding='utf-8')
    with pytest.raises(SnapshotError, match='Duplicate snapshot manifest key'):
        validate_snapshot(root)


@pytest.mark.parametrize('bad_length', [None, 0, 10])
def test_scheduled_matches_have_a_valid_series_length(tmp_path, bad_length):
    root = tmp_path / 'snapshot'
    shutil.copytree(default_fixture(), root)
    path = root / 'gold/matches.parquet'
    original = pq.read_table(path)
    matches = original.to_pylist()
    scheduled = next(row for row in matches if row['status'] == 'scheduled')
    scheduled['best_of'] = bad_length
    pq.write_table(pa.Table.from_pylist(matches, schema=original.schema), path)
    manifest_path = root / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest['files']['gold/matches.parquet'] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
    with pytest.raises(SnapshotError, match='Invalid canonical match series length'):
        validate_snapshot(root)


def test_snapshot_validation_hashes_binary_payload_without_reading_it_all_at_once(tmp_path, monkeypatch):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    payload = root / "opaque.bin"
    content = b"fixture payload" * (1 << 16)
    payload.write_bytes(content)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"][payload.name] = hashlib.sha256(content).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    read_bytes = type(payload).read_bytes

    def no_full_payload_read(path):
        if path == payload.resolve():
            raise AssertionError("binary payload was read in one allocation")
        return read_bytes(path)

    monkeypatch.setattr(type(payload), "read_bytes", no_full_payload_read)
    assert validate_snapshot(root) == manifest
    with payload.open("r+b") as stream:
        stream.write(b"tamper")
    with pytest.raises(SnapshotError, match="Checksum mismatch: opaque.bin"):
        validate_snapshot(root)


@pytest.mark.parametrize("where", ["record", "probabilities"])
def test_snapshot_rejects_repeated_prediction_fields_even_with_an_updated_checksum(tmp_path, where):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "predictions.json"
    values = json.loads(path.read_bytes())
    if where == "record":
        duplicate = {"match_id": values[0]["match_id"]}
        extra = json.dumps(duplicate)[1:-1]
        body = json.dumps(values).replace("[{", "[{" + extra + ",", 1)
    else:
        probabilities = values[0]["probabilities"]
        key, value = next(iter(probabilities.items()))
        extra = json.dumps({key: value})[1:-1]
        values[0]["probabilities"] = "numeric-fields-placeholder"
        fields = json.dumps(probabilities)[1:]
        body = json.dumps(values).replace('"numeric-fields-placeholder"', "{" + extra + "," + fields, 1)
    raw = body.encode("utf-8")
    path.write_bytes(raw)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["files"]["predictions.json"] = hashlib.sha256(raw).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(SnapshotError, match="Duplicate predictions JSON key"):
        validate_snapshot(root)


def test_snapshot_routes_reject_live_context_instead_of_ignoring_it(tmp_path):
    agent = Copilot(default_fixture(), tmp_path)
    with TestClient(create_app(agent)) as client:
        question = {"question": "List matches", "mode": "evidence"}
        live = {"provider": "pandascore", "snapshot_fingerprint": "a" * 64}
        result = client.post("/chat", json=question)
        assert result.status_code == 200
        rating = {"trace_id": result.json()["trace_id"], "rating": 1}
        assert client.post("/chat", json={**question, **live}).status_code == 422
        assert client.post("/feedback", json={**rating, **live}).status_code == 422
        assert client.post("/feedback", json=rating).status_code == 200


@pytest.mark.parametrize("version", ["", "  ", "dev\n1", "v\x7f"])
def test_snapshot_rejects_unusable_producer_version(tmp_path, version):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["producer_version"] = version
    path.write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError, match="producer version"):
        validate_snapshot(root)


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "1e999", "-1e999"])
def test_snapshot_rejects_nonfinite_json_inside_optional_metadata(tmp_path, token):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "quality.json"
    original = path.read_text()
    manifest = json.loads((root / "manifest.json").read_text())

    def reseal(value):
        path.write_text('{"extra":{"reading":' + value + '},' + original.lstrip()[1:])
        manifest["files"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        (root / "manifest.json").write_text(json.dumps(manifest))

    reseal(json.dumps(token))
    validate_snapshot(root)
    reseal(token)
    with pytest.raises(SnapshotError, match="Non-finite snapshot quality"):
        validate_snapshot(root)


@pytest.mark.parametrize("change", ["ahead", "behind", "corrected", "status", "score"])
def test_match_history_ends_at_canonical_revision(tmp_path, change):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    name = "gold/match_history.parquet"
    path = root / name
    table = pq.read_table(path)
    rows = table.to_pylist()
    match_id = next(row["match_id"] for row in rows if row["revision"] == 2)
    versions = sorted((r for r in rows if r["match_id"] == match_id), key=lambda r: r["revision"])
    if change == "ahead":
        versions[-1]["revision"] += 1
    elif change == "behind":
        rows.remove(versions[-1])
    elif change == "score":
        result = next(r for r in rows if r["sport"] == "football" and r["status"] == "finished"
                      and r["revision"] == max(v["revision"] for v in rows if v["match_id"] == r["match_id"]))
        result["score_a"] = (result["score_a"] + 1) % 51
    elif change == "status":
        scheduled = next(r for r in rows if r["status"] == "scheduled"
                         and r["revision"] == max(v["revision"] for v in rows if v["match_id"] == r["match_id"]))
        scheduled["status"] = "postponed"
    else:
        versions[0]["team_a"] = "Earlier club name"
    pq.write_table(pa.Table.from_pylist(rows[::-1], schema=table.schema), path)
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    if change == "corrected":
        assert validate_snapshot(root) == manifest
    else:
        with pytest.raises(SnapshotError, match="match history revision"):
            validate_snapshot(root)
