"""Offline consumer contract tests using a small subset of the checked CC0 package."""

import hashlib
import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient

from arena_copilot.agent import Copilot
from arena_copilot.api import create_app
from arena_copilot.openfootball import (
    OpenFootballResearch,
    ResearchError,
    _alias_maps,
    _matching_alias_maps,
    default_research,
    validate_research,
)
from arena_copilot.snapshot import default_fixture


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def sha(value):
    return hashlib.sha256(value).hexdigest()


def write_json(root, name, value):
    (root / f"{name}.json").write_bytes(encode(value) + b"\n")


def seal(root, *, update_gold=False):
    manifest = json.loads((root / "manifest.json").read_text())
    payload = {name: json.loads((root / f"{name}.json").read_text(encoding="utf-8")) for name in
               ("matches", "history", "sources", "competitions", "quality", "lineage", "quarantine", "polls")}
    if update_gold:
        for name, table in (("matches", "matches"), ("history", "match_history")):
            schema = pq.read_schema(root / f"gold/{table}.parquet")
            pq.write_table(pa.Table.from_pylist(payload[name], schema=schema), root / f"gold/{table}.parquet")
    manifest.update(matches=len(payload["matches"]), revisions=len(payload["history"]),
                    sources=len(payload["sources"]), quarantine_rows=len(payload["quarantine"]))
    manifest["dataset_version"] = sha(encode(dict(as_of=manifest["as_of"], **payload)))[:16]
    manifest["files"] = {p.relative_to(root).as_posix(): sha(p.read_bytes()) for p in sorted(root.rglob("*"))
                         if p.is_file() and p.name != "manifest.json"}
    write_json(root, "manifest", manifest)


@pytest.fixture
def package(tmp_path):
    root = tmp_path / "package"
    shutil.copytree(default_research(), root)
    original = validate_research(root)
    edition = next(e for e in original["competitions"] if e["edition_id"] == "colombia-primera-a-2025")
    subset = [r for r in original["matches"] if r["edition_id"] == edition["edition_id"]]
    observed = next(r for r in subset if r["result_status"] == "observed_result")
    unknown = next(r for r in subset if r["kickoff_precision"] == "date_only" and r["result_status"] == "unknown_result")
    rows = sorted([observed, unknown], key=lambda r: r["match_id"])
    teams = {r[f"team_{s}_id"]: r[f"team_{s}"] for r in rows for s in ("a", "b")}
    edition = dict(edition, match_count=2, observed_results=1, unknown_results=1,
        date_only=sum(r["local_time"] is None for r in rows), local_minute=sum(r["local_time"] is not None for r in rows),
        coverage_start=min(r["source_date"] for r in rows), coverage_end=max(r["source_date"] for r in rows),
        participants=[dict(team_id=k, team_name=teams[k]) for k in sorted(teams)])
    source = next(s for s in original["sources"] if s["source_id"] == edition["edition_id"])
    poll = next(p for p in original["polls"] if p["source_id"] == edition["edition_id"])
    poll = dict(poll, changed=2)
    quality = dict(original["quality"], match_count=2, revision_count=2, source_count=1, observed_results=1,
        unknown_results=1, date_only=edition["date_only"], local_minute=edition["local_minute"],
        unresolved_timezones=2, unresolved_team_identities=len(teams), prediction_ineligible=2)
    if original["manifest"]["research_version"] == "openfootball-research-2.0":
        quality["offset_minute"] = 0
    for name, value in dict(matches=rows, history=rows, sources=[source], competitions=[edition], quality=quality,
                            polls=[poll]).items():
        write_json(root, name, value)
    manifest = original["manifest"]
    manifest["as_of"] = poll["observed_at"]
    write_json(root, "manifest", manifest)
    seal(root, update_gold=True)
    return root


@pytest.mark.parametrize("first_identity", ["Research Café", "Reviewed Club"])
def test_source_alias_policy_must_remain_consistent_across_rows(first_identity):
    namespace = "example-league"
    team = "Research Café"
    alias = "Reviewed Club"
    maps = _alias_maps({" Research Cafe\u0301 ": alias})

    def row(identity):
        return {
            "team_a": team,
            "team_a_id": "openfootball:team:" + sha(encode([namespace, identity]))[:24],
            "team_b": "Other Club",
            "team_b_id": "openfootball:team:" + sha(encode([namespace, "Other Club"]))[:24],
        }

    remaining = _matching_alias_maps(row(first_identity), namespace, maps)
    assert len(remaining) == 1
    assert _matching_alias_maps(row(first_identity), namespace, remaining) == remaining
    other = alias if first_identity == team else team
    with pytest.raises(ResearchError, match="Name-derived team identity is inconsistent"):
        _matching_alias_maps(row(other), namespace, remaining)


def test_colliding_normalized_aliases_keep_only_literal_lookup():
    aliases = {"Research Café": "Literal Club", " Research Cafe\u0301 ": "Different Club"}
    assert _alias_maps(aliases) == (aliases,)


@pytest.mark.parametrize(("day", "wall", "offset"), [
    ("0001-01-01", "00:00", 60),
    ("9999-12-31", "23:00", -60),
])
def test_numeric_kickoff_beyond_utc_calendar_is_a_research_error(tmp_path, day, wall, offset):
    root = tmp_path / "package"
    shutil.copytree(default_research(), root)
    matches = json.loads((root / "matches.json").read_text(encoding="utf-8"))
    row = next(match for match in matches if match["utc_offset_minutes"] is not None)
    row.update(source_date=day, local_time=wall, utc_offset_minutes=offset)
    write_json(root, "matches", matches)
    seal(root, update_gold=True)

    with pytest.raises(ResearchError, match="UTC kickoff is outside the supported calendar"):
        validate_research(root)


@pytest.mark.parametrize("aliases", [False, 0, "", []])
def test_resealed_source_rejects_falsy_aliases_that_are_not_mappings(package, aliases):
    sources = json.loads((package / "sources.json").read_text(encoding="utf-8"))
    sources[0]["team_aliases"] = aliases
    write_json(package, "sources", sources)
    seal(package)
    with pytest.raises(ResearchError, match="Invalid reviewed alias mapping"):
        validate_research(package)


def test_real_package_and_small_subset_preserve_unknown_time_and_score(package):
    research = OpenFootballResearch(package)
    assert len(research.payload["matches"]) == 2
    assert all(r["start_time"] is None and r["completed_at"] is None and r["timezone"] is None
               and r["prediction_eligible"] is False for r in research.payload["matches"])
    unknown = next(r for r in research.payload["matches"] if r["result_status"] == "unknown_result")
    assert unknown["score_a"] is None and unknown["score_b"] is None and unknown["local_time"] is None
    detail = research.match(unknown["match_id"])
    assert detail["forecast_status"] == "unavailable_unresolved_time_and_target"
    assert detail["history_basis"] == "retrospective_source_observations"
    assert detail["revisions"][0]["observed_at"].startswith("2026-10-06")


def test_search_accepts_equivalent_composed_and_decomposed_text():
    import unicodedata

    research = OpenFootballResearch(default_research())
    for search, query in ((research.teams, "Málaga"), (research.competitions, "División"), (research.matches, "Málaga")):
        composed = search(search=query)
        assert composed["total"] > 0
        assert search(search=unicodedata.normalize("NFD", query)) == composed


def test_parameterized_api_filters_and_source_dates_apply_before_pagination(package, tmp_path):
    research = OpenFootballResearch(package)
    agent = Copilot(default_fixture(), tmp_path / "agent")
    with TestClient(create_app(agent, research)) as client:
        assert client.get("/api/open-football/health").json()["predictions_available"] is False
        data = client.get("/api/open-football/snapshot").json()
        assert data["manifest"]["data_kind"] == "open_data" and len(data["matches"]) == 2
        first = client.get("/open-football/matches?limit=1&offset=0").json()
        second = client.get("/open-football/matches?limit=1&offset=1").json()
        assert first["total"] == 2 and first["rows"][0]["match_id"] != second["rows"][0]["match_id"]
        unknown = next(r for r in data["matches"] if r["result_status"] == "unknown_result")
        filtered = client.get("/open-football/matches", params={"result_status": "unknown_result",
            "date_from": unknown["source_date"], "date_to": unknown["source_date"], "team_id": unknown["team_a_id"]}).json()
        assert filtered["total"] == 1 and filtered["date_basis"] == "source_calendar_date"
        assert client.get("/open-football/matches", params={"search": "' OR 1=1 --"}).json()["rows"] == []
        assert client.get("/open-football/competitions?region=Europe").json()["total"] == 0
        assert client.get("/open-football/competitions/colombia-primera-a-2025").json()["total"] == 2
        assert client.get(f"/open-football/matches/{unknown['match_id']}").json()["match"]["score_a"] is None
        assert client.get("/open-football/matches/unlisted").status_code == 404
        assert client.get("/open-football/competitions/unlisted").status_code == 404
        assert client.get("/open-football/matches?limit=101").status_code == 422
        assert client.get("/open-football/matches?result_status=scheduled").status_code == 422
        assert client.get("/open-football/matches?date_from=2026-10-06&date_to=2025-01-01").status_code == 400
        assert client.get("/matches?limit=1").json()["data_kind"] == "synthetic"


@pytest.mark.parametrize("kind", ["clock", "score", "poll", "quality", "directory", "source", "revision"])
def test_resealed_semantic_tampering_is_rejected(package, kind):
    value = json.loads((package / "matches.json").read_text(encoding="utf-8"))
    if kind in ("clock", "score", "revision"):
        if kind == "clock":
            value[0]["start_time"] = value[0]["source_date"] + "T00:00:00Z"
        elif kind == "score":
            value[0]["score_a"] = 50
        else:
            value[0]["revision"] = 2
        write_json(package, "matches", value)
    else:
        name = {"poll": "polls", "quality": "quality", "directory": "competitions", "source": "sources"}[kind]
        value = json.loads((package / f"{name}.json").read_text(encoding="utf-8"))
        if kind == "poll":
            value[0]["changed"] = 0
        elif kind == "quality":
            value["unknown_results"] = 0
        elif kind == "directory":
            value[0]["match_count"] = 200
        else:
            value[0]["path"] = "2025/unauthorised.json"
        write_json(package, name, value)
    seal(package, update_gold=True)
    with pytest.raises(ResearchError):
        validate_research(package)


def test_checksum_extra_file_and_parquet_parity_fail_closed(package):
    path = package / "matches.json"
    original = path.read_bytes()
    path.write_bytes(original + b" ")
    with pytest.raises(ResearchError, match="Checksum"):
        validate_research(package)
    path.write_bytes(original)
    (package / "unlisted.json").write_text("[]")
    with pytest.raises(ResearchError, match="extra"):
        validate_research(package)
    (package / "unlisted.json").unlink()
    rows = json.loads(original)
    rows.reverse()
    write_json(package, "matches", rows)
    seal(package)
    with pytest.raises(ResearchError, match="Parquet disagree"):
        validate_research(package)


def test_duplicate_json_keys_fail_closed(package):
    (package / "manifest.json").write_bytes(b'{"research_version":"a","research_version":"b"}')
    with pytest.raises(ResearchError, match="Duplicate JSON key"):
        validate_research(package)


def test_queries_keep_validated_dataset_when_disk_file_changes_after_startup(package):
    research = OpenFootballResearch(package)
    before = research.matches()
    # The running reader owns its verified observations. A corrupted later file
    # cannot replace query values while retaining an earlier version/fingerprint.
    (package / "gold/matches.parquet").write_bytes(b"not parquet")
    after = research.matches()
    assert after == before and len(after["rows"]) == 2
    assert research.match(after["rows"][0]["match_id"])["match"] == after["rows"][0]
    with pytest.raises(ResearchError, match="Checksum"):
        OpenFootballResearch(package)


def test_unavailable_research_is_explicit_and_synthetic_api_remains_available(tmp_path, monkeypatch):
    monkeypatch.setenv("ARENA_OPEN_FOOTBALL", str(tmp_path / "absent"))
    agent = Copilot(default_fixture(), tmp_path / "agent")
    with TestClient(create_app(agent)) as client:
        assert client.get("/open-football/health").status_code == 503
        assert client.get("/health").json()["data_kind"] == "synthetic"


def test_resealed_float_score_gold_schema_is_rejected(package):
    for name, table in (("matches", "matches"), ("history", "match_history")):
        rows = json.loads((package / f"{name}.json").read_text(encoding="utf-8"))
        known = next(r for r in rows if r["result_status"] == "observed_result")
        known["score_a"] = float(known["score_a"])
        excluded = {"edition_id", "revision", "event_id", "observed_at", "source_sha256", "source_url", "license", "license_url"}
        business = {k: v for k, v in known.items() if k not in excluded}
        known["event_id"] = f"{known['match_id']}:{known['revision']}:{sha(encode(business))[:16]}"
        write_json(package, name, rows)
        original = pq.read_schema(package / f"gold/{table}.parquet")
        schema = pa.schema([pa.field(f.name, pa.float64()) if f.name == "score_a" else f for f in original])
        pq.write_table(pa.Table.from_pylist(rows, schema=schema), package / f"gold/{table}.parquet")
    seal(package)
    with pytest.raises(ResearchError, match="schema"):
        validate_research(package)


def test_resealed_quarantine_rejects_overflowing_numbers(package):
    polls = json.loads((package / "polls.json").read_text(encoding="utf-8"))
    poll = polls[0]
    poll["quarantined"] = 1
    write_json(package, "polls", polls)
    quality = json.loads((package / "quality.json").read_text(encoding="utf-8"))
    quality["quarantine_rows"] = 1
    write_json(package, "quality", quality)
    problem = dict(source_id=poll["source_id"], sha256=poll["sha256"],
                   row_index=0, reason="Unsupported source row", observed_at=poll["observed_at"])
    write_json(package, "quarantine", [dict(problem, raw_json='{"amount": 1.25e2}')])
    seal(package)
    validate_research(package)

    write_json(package, "quarantine", [dict(problem, raw_json='{"amount": 1e400}')])
    seal(package)
    with pytest.raises(ResearchError, match="Nonfinite JSON value"):
        validate_research(package)


@pytest.mark.parametrize("reuse_current", [True, False])
def test_304_validates_current_source_archive_after_a_new_collection(package, reuse_current):
    polls = json.loads((package / "polls.json").read_text())
    first = polls[0]
    start = datetime.fromisoformat(first["observed_at"].replace("Z", "+00:00"))
    new_sha = "f" * 64
    assert new_sha != first["sha256"]
    changed = dict(first, poll_id=first["poll_id"] + 1, sha256=new_sha, changed=0, quarantined=0,
                   observed_at=(start + timedelta(seconds=1)).isoformat())
    last = dict(changed, poll_id=changed["poll_id"] + 1, status="not_modified",
                sha256=new_sha if reuse_current else first["sha256"],
                observed_at=(start + timedelta(seconds=2)).isoformat())
    write_json(package, "polls", [first, changed, last])
    manifest = json.loads((package / "manifest.json").read_text())
    manifest.update(as_of=last["observed_at"], generated_at=last["observed_at"])
    write_json(package, "manifest", manifest)
    seal(package)
    if reuse_current:
        assert validate_research(package)["manifest"]["as_of"] == last["observed_at"]
    else:
        with pytest.raises(ResearchError, match="304 poll does not reference the current source archive"):
            validate_research(package)


@pytest.mark.parametrize("kind", ["quarantine_excess", "unknown_304_archive", "backwards_poll"])
def test_resealed_invalid_poll_evidence_is_rejected(package, kind):
    polls = json.loads((package / "polls.json").read_text(encoding="utf-8"))
    if kind == "quarantine_excess":
        polls[0]["quarantined"] = 1
        problems = [dict(source_id=polls[0]["source_id"], sha256=polls[0]["sha256"],
            row_index=index, reason="Unsupported source row", observed_at=polls[0]["observed_at"], raw_json="null")
            for index in (0, 1)]
        write_json(package, "quarantine", problems)
        quality = json.loads((package / "quality.json").read_text())
        quality["quarantine_rows"] = 2
        write_json(package, "quality", quality)
    else:
        old = polls[0]
        observed = datetime.fromisoformat(old["observed_at"].replace("Z", "+00:00"))
        later = (observed + timedelta(seconds=1) if kind == "unknown_304_archive" else observed - timedelta(seconds=1))
        newer = dict(old, poll_id=old["poll_id"] + 1, observed_at=later.isoformat().replace("+00:00", "Z"),
                     status="not_modified", changed=0, quarantined=0)
        if kind == "unknown_304_archive":
            newer["sha256"] = "f" * 64
            manifest = json.loads((package / "manifest.json").read_text())
            manifest["as_of"] = newer["observed_at"]
            write_json(package, "manifest", manifest)
        polls.append(newer)
    write_json(package, "polls", polls)
    seal(package)
    with pytest.raises(ResearchError, match="Quarantine|304|backwards"):
        validate_research(package)


def test_research_reader_checks_the_configured_root_before_resolving_it(package, tmp_path):
    alias = tmp_path / "research-link"
    alias.symlink_to(package, target_is_directory=True)
    assert OpenFootballResearch(package).manifest["matches"] == 2
    with pytest.raises(ResearchError, match="Research root symlinks are forbidden"):
        OpenFootballResearch(alias)


def test_research_export_cannot_add_a_file_to_the_input_package(package):
    from arena_copilot.openfootball import write_public_research

    manifest = (package / "manifest.json").read_bytes()
    output = package / "open-football.json"
    with pytest.raises(ResearchError, match="output must be outside the input package"):
        write_public_research(package, output)
    assert not output.exists()
    assert (package / "manifest.json").read_bytes() == manifest
    validate_research(package)


def test_research_export_preserves_the_previous_asset_on_write_error(tmp_path, monkeypatch):
    from pathlib import Path
    from arena_copilot import openfootball

    class Research:
        def __init__(self, root):
            self.root = root
            self.calls = 0

        def snapshot(self):
            self.calls += 1
            assert self.calls == 1
            return {"verified": True}

    output = tmp_path / "open-football.json"
    output.write_bytes(b'{"previous":true}\n')
    monkeypatch.setattr(openfootball, "OpenFootballResearch", Research)
    write_text = Path.write_text

    def interrupted(path, content, **kwargs):
        write_text(path, content[:8], **kwargs)
        raise OSError("incomplete export")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", interrupted)
        with pytest.raises(OSError, match="incomplete export"):
            openfootball.write_public_research(tmp_path / "input", output)

    assert output.read_bytes() == b'{"previous":true}\n'
    assert list(tmp_path.iterdir()) == [output]
    assert openfootball.write_public_research(tmp_path / "input", output) == {"verified": True}
    assert output.read_bytes() == b'{"verified":true}\n'


@pytest.mark.parametrize("spelling", ["compact", "week"])
def test_source_date_filters_normalize_accepted_iso_spellings(package, spelling):
    from datetime import date

    research = OpenFootballResearch(package)
    day = research.payload["matches"][0]["source_date"]
    normal = research.matches(date_from=day, date_to=day)
    assert normal["total"] > 0
    if spelling == "compact":
        alternative = day.replace("-", "")
    else:
        year, week, weekday = date.fromisoformat(day).isocalendar()
        alternative = f"{year}-W{week:02d}-{weekday}"
    assert research.matches(date_from=alternative, date_to=alternative) == normal


def test_team_profile_name_follows_the_latest_observation(monkeypatch, tmp_path):
    edition = {"edition_id": "example-2026", "name": "Example League", "region": "Europe", "season": "2026"}
    common = dict(edition_id=edition["edition_id"], team_namespace="example", team_a_id="club-one",
                  team_b_id="club-two", team_b="Other Club", result_status="unknown_result", local_time=None)
    rows = [
        dict(common, match_id="m2", source_date="2026-10-04", team_a="New Club",
             observed_at="2026-10-06T12:19:27.000001Z"),
        dict(common, match_id="m1", source_date="2026-10-05", team_a="Former Club",
             observed_at="2026-10-06T12:19:27Z"),
    ]
    payload = {
        "manifest": dict(research_version="openfootball-research-2.0", dataset_version="fixture",
                         as_of="2026-10-06T12:19:28Z", precision_note="Fixture", coverage_note="Fixture"),
        "snapshot_fingerprint": "fixture", "competitions": [edition], "matches": rows,
    }
    monkeypatch.setattr("arena_copilot.openfootball.validate_research", lambda _: payload)
    research = OpenFootballResearch(tmp_path)

    [team] = research.teams(search="New Club")["rows"]
    assert team["team_id"] == "club-one" and team["record_count"] == 2
    assert research.teams(search="Former Club")["rows"] == []
    detail = research.team("club-one")["team"]
    assert detail["team_name"] == "New Club"
    assert detail["latest_source_date"] == "2026-10-05"


def test_research_checksums_stream_parquet_and_detect_changed_bytes(package, monkeypatch):
    parquet = package / "gold/match_history.parquet"
    identity = parquet.resolve()
    body = parquet.read_bytes()
    read_bytes = Path.read_bytes

    def no_buffered_parquet_read(path):
        if path.resolve() == identity:
            raise AssertionError("Parquet checksum must stream the file")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", no_buffered_parquet_read)
    versions = validate_research(package)["manifest"]
    assert versions["files"]["gold/match_history.parquet"] == sha(body)
    parquet.write_bytes(body + b"changed")
    with pytest.raises(ResearchError, match="Checksum mismatch: gold/match_history.parquet"):
        validate_research(package)


def test_research_manifest_requires_a_mapping_from_paths_to_checksums(package):
    manifest = json.loads((package / "manifest.json").read_bytes())
    manifest["files"] = list(manifest["files"])
    write_json(package, "manifest", manifest)
    with pytest.raises(ResearchError, match="Research manifest files must be a mapping"):
        validate_research(package)


def test_research_manifest_rejects_an_overflowing_json_number(package):
    manifest = package / "manifest.json"
    document = json.loads(manifest.read_bytes())
    document["precision_note"] = "numeric-placeholder"
    manifest.write_bytes(encode(document).replace(b'"numeric-placeholder"', b'1e400'))

    with pytest.raises(ResearchError, match="Nonfinite JSON value"):
        validate_research(package)


@pytest.mark.parametrize("field,value", [("precision_note", 1.25), ("coverage_note", " \t "), ("coverage_note", None)])
def test_research_manifest_requires_nonblank_scope_notes(package, field, value):
    path = package / "manifest.json"
    manifest = json.loads(path.read_bytes())
    manifest[field] = value
    write_json(package, "manifest", manifest)

    with pytest.raises(ResearchError, match="Research scope notes must be nonempty strings"):
        OpenFootballResearch(package)
