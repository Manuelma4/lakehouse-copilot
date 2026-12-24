"""Original tiny TEST ONLY API-labelled fixtures, never provider acquisition.

No requests, credentials, real team data, models, or public fixtures are used.
"""

import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from arena_copilot.live import LiveRegistry, create_live_router
import arena_copilot.live as live_module

NOW = datetime(2026, 10, 6, 14, tzinfo=timezone.utc)


def timestamp(value):
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def match(provider="football-data", ident="one", revision=1, **changes):
    # API-labelled solely to exercise the importer boundary. Original fixture
    # identifiers/names are explicitly test-only, not scraped/provider facts.
    row = dict(event_id=f"{provider}:test:{ident}:{revision}", match_id=f"{provider}:test:{ident}",
               provider=provider, sport="football" if provider == "football-data" else "valorant",
               competition="TEST ONLY Original Competition", revision=revision,
               team_a_id=f"{provider}:test:a", team_a="TEST ONLY Maple",
               team_b_id=f"{provider}:test:b", team_b="TEST ONLY Pine",
               start_time=timestamp(NOW-timedelta(days=1)), observed_at=timestamp(NOW-timedelta(hours=1)),
               completed_at=timestamp(NOW-timedelta(hours=3)), status="finished", score_a=2, score_b=1,
               best_of=1 if provider == "football-data" else 3)
    row.update(changes)
    return row


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True), encoding="utf-8")


def publish(base, provider="football-data", rows=None, *, manifest_changes=None):
    rows = rows or [match(provider)]
    version = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:16]
    directory = base / provider / "snapshots" / f"snapshot-{version}-00000001"
    directory.mkdir(parents=True)
    for name, payload in {
        "catalog.json": [], "metrics.json": [], "lineage.json": [],
        "quality.json": {
            "summary": {"valid_events": len(rows), "quarantined": 0, "last_run_status": "succeeded"},
            "checks": [],
        },
        "incidents.json": [], "predictions.json": [],
        "model_report.json": {"status": "unavailable", "data_kind": "api", "test_only": True},
    }.items():
        write_json(directory / name, payload)
    (directory / "docs").mkdir()
    (directory / "docs/test-only.md").write_text(
        "Original simulated API-labelled test fixture. No actual provider data was acquired.", encoding="utf-8")
    (directory / "gold").mkdir()
    pq.write_table(pa.Table.from_pylist(rows), directory / "gold/matches.parquet")
    schema = pa.schema([(key, pa.int64() if key in {"matches", "wins", "draws", "losses", "score_for", "score_against"}
                         else pa.float64() if key == "win_rate" else pa.string())
                        for key in ["sport", "team_id", "team_name", "matches", "wins", "draws", "losses",
                                    "win_rate", "score_for", "score_against", "last_match_at"]])
    stats = {}
    for row in rows:
        if row["status"] != "finished":
            continue
        for side, other in (("a", "b"), ("b", "a")):
            sport, team = row["sport"], row[f"team_{side}_id"]
            scored, conceded = int(row[f"score_{side}"]), int(row[f"score_{other}"])
            aggregate = stats.setdefault((sport, team), dict(sport=sport, team_id=team,
                team_name=row[f"team_{side}"], matches=0, wins=0, draws=0, losses=0, score_for=0, score_against=0,
                last_match_at=row["completed_at"]))
            aggregate["matches"] += 1
            aggregate["wins"] += scored > conceded
            aggregate["draws"] += scored == conceded
            aggregate["losses"] += scored < conceded
            aggregate["score_for"] += scored
            aggregate["score_against"] += conceded
            aggregate["last_match_at"] = max(aggregate["last_match_at"], row["completed_at"],
                key=lambda value: datetime.fromisoformat(value.replace("Z", "+00:00")))
    for aggregate in stats.values():
        aggregate["win_rate"] = aggregate["wins"] / aggregate["matches"]
    pq.write_table(pa.Table.from_pylist(list(stats.values()), schema=schema), directory / "gold/team_stats.parquet")
    manifest = dict(schema_version="2.0", dataset_version=version, producer_version="test-only",
                    generated_at=timestamp(NOW-timedelta(minutes=2)), as_of=max(r["observed_at"] for r in rows),
                    data_kind="api", providers=[provider], files={
                        p.relative_to(directory).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in directory.rglob("*") if p.is_file()
                    })
    manifest.update(manifest_changes or {})
    write_json(directory / "manifest.json", manifest)
    return directory


def status(base, provider="football-data", snapshot=None, **changes):
    payload = dict(schema_version="arena-live-status-1.0", provider=provider, data_kind="api",
                   status="ready" if snapshot else "awaiting_credentials",
                   last_attempt_at=timestamp(NOW-timedelta(seconds=20)) if snapshot else None,
                   last_success_at=timestamp(NOW-timedelta(seconds=10)) if snapshot else None,
                   last_change_at=timestamp(NOW-timedelta(minutes=1)) if snapshot else None,
                   poll_interval_seconds=60, last_error_code=None if snapshot else "awaiting_credentials",
                   latest_snapshot=snapshot.name if snapshot else None,
                   poll_counts=dict(attempted=1 if snapshot else 0, succeeded=1 if snapshot else 0,
                                    failed=0, awaiting_credentials=0, quota_limited=0, interrupted=0),
                   last_poll=dict(source_rows=1 if snapshot else 0, changed_rows=1 if snapshot else 0,
                                  unsupported_rows=0, requests=1 if snapshot else 0),
                   capabilities=dict(tier="free", update_mode="polled_rest",
                                     scores_delayed=True if provider == "football-data" else None,
                                     fixtures_and_results=True, in_game_round_feed=False),
                   request_budget=dict(limit=10 if provider == "football-data" else 1000,
                                       window_seconds=60 if provider == "football-data" else 3600,
                                       used=1 if snapshot else 0,
                                       remaining=(10 if provider == "football-data" else 1000)-(1 if snapshot else 0)))
    if changes.get("last_success_at") and not snapshot:
        payload["poll_counts"].update(attempted=1, succeeded=1)
    payload.update(changes)
    destination = base / provider / "snapshots/LIVE_STATUS.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Mimic the producer's single atomic pointer/status publication.
    temporary = destination.with_suffix(".tmp")
    write_json(temporary, payload)
    temporary.replace(destination)
    return payload


def client(registry):
    app = FastAPI()
    app.include_router(create_live_router(registry))
    return TestClient(app)


@pytest.mark.parametrize(("state", "attempted"), [("ready", 2), ("polling", 1), ("polling", 3)])
def test_only_the_current_poll_can_be_unfinished(tmp_path, state, attempted):
    status(tmp_path, snapshot=publish(tmp_path), status=state,
           poll_counts=dict(attempted=attempted, succeeded=1, failed=0, awaiting_credentials=0,
                            quota_limited=0, interrupted=0))
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    assert registry.provider_health("football-data")["status"] == "invalid_publication"


@pytest.mark.parametrize(("changed", "unsupported"), [(3, 0), (0, 3), (1, 2)])
def test_last_poll_cannot_account_for_more_rows_than_collected(tmp_path, changed, unsupported):
    snapshot = publish(tmp_path)
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    for count in (3, 4):
        status(tmp_path, snapshot=snapshot, last_poll=dict(
            source_rows=count, changed_rows=changed, unsupported_rows=unsupported, requests=1))
        assert registry.provider_health("football-data")["status"] == "ready"
    status(tmp_path, snapshot=snapshot, last_poll=dict(
        source_rows=2, changed_rows=changed, unsupported_rows=unsupported, requests=1))
    assert registry.provider_health("football-data")["status"] == "invalid_publication"


def test_success_timestamps_must_agree_with_the_poll_history(tmp_path):
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    counts = dict(attempted=1, succeeded=1, failed=0, awaiting_credentials=0, quota_limited=0, interrupted=0)
    for changes in (dict(last_change_at=timestamp(NOW)), dict(poll_counts=counts),
                    dict(status="empty", last_success_at=timestamp(NOW), poll_counts=dict(counts, attempted=0, succeeded=0))):
        status(tmp_path, **changes)
        assert registry.provider_health("football-data")["status"] == "invalid_publication"
    status(tmp_path, status="empty", last_success_at=timestamp(NOW), poll_counts=counts)
    assert registry.provider_health("football-data")["status"] == "empty"


def test_in_progress_poll_can_lack_a_terminal_outcome(tmp_path):
    snapshot = publish(tmp_path)
    status(tmp_path, snapshot=snapshot, status="polling",
           poll_counts=dict(attempted=2, succeeded=1, failed=0, awaiting_credentials=0,
                            quota_limited=0, interrupted=0))
    capture = LiveRegistry(tmp_path, clock=lambda: NOW).capture("football-data")
    assert capture.status.poll_counts.attempted == 2
    assert capture.dataset is not None


def test_hot_reload_versions_replay_health_and_request_immutability(tmp_path):
    first = publish(tmp_path)
    status(tmp_path, snapshot=first)
    clock = [NOW]
    registry = LiveRegistry(tmp_path, clock=lambda: clock[0])
    with client(registry) as api:
        old = api.get("/live/matches", params={"provider": "football-data"}).json()
        assert old["status"] == "ready" and old["rows"][0]["score_a"] == 2
        captured_before_update = registry.capture("football-data")
        clock[0] += timedelta(minutes=1)
        status(tmp_path, snapshot=first, last_success_at=timestamp(clock[0]),
               last_attempt_at=timestamp(clock[0]-timedelta(seconds=1)),
               last_poll=dict(source_rows=1, changed_rows=0, unsupported_rows=0, requests=1))
        replay = api.get("/live/matches", params={"provider": "football-data"}).json()
        assert replay["dataset_version"] == old["dataset_version"]
        assert replay["snapshot_fingerprint"] == old["snapshot_fingerprint"]
        assert replay["cutoff"] == old["cutoff"] == timestamp(NOW-timedelta(hours=1))
        assert replay["poll_age_seconds"] == 0
        assert replay["last_poll"]["changed_rows"] == 0
        assert replay["rows"][0]["status"] == "finished"  # A fresh poll never invents IN_PLAY.
        second = publish(tmp_path, rows=[match(revision=2, score_a=4)])
        status(tmp_path, snapshot=second, last_success_at=timestamp(clock[0]))
        current = api.get("/live/matches", params={"provider": "football-data"}).json()
        assert current["dataset_version"] != old["dataset_version"]
        assert current["snapshot_fingerprint"] != old["snapshot_fingerprint"]
        assert current["rows"][0]["score_a"] == 4
        assert captured_before_update.dataset.by_id["football-data:test:one"].score_a == 2
        assert captured_before_update.dataset.fingerprint == old["snapshot_fingerprint"]
        # The established pointer queries memory, not mutable source Parquet.
        (second / "gold/matches.parquet").write_bytes(b"tampered after validated import")
        degraded = api.get("/live/matches", params={"provider": "football-data"}).json()
        assert degraded["status"] == "invalid_publication" and degraded["serving_last_good"]
        assert degraded["rows"][0]["score_a"] == 4
        assert degraded["snapshot_fingerprint"] == current["snapshot_fingerprint"]
        assert degraded["stale"]
    registry.close()


def test_capture_samples_clock_after_status_read_without_accepting_actual_future_clocks(tmp_path, monkeypatch):
    first = publish(tmp_path)
    status(tmp_path, snapshot=first)
    clock = [NOW]
    registry = LiveRegistry(tmp_path, clock=lambda: clock[0])
    before = registry.capture("football-data")
    read_started, resume_read = threading.Event(), threading.Event()
    original_read, captures = live_module._read, []

    def synchronized_read(path, limit):
        if path.name == "LIVE_STATUS.json":
            read_started.set()
            assert resume_read.wait(timeout=10), "Test did not release the bounded status read"
        return original_read(path, limit)

    monkeypatch.setattr(live_module, "_read", synchronized_read)
    worker = threading.Thread(target=lambda: captures.append(registry.capture("football-data")), daemon=True)
    worker.start()
    try:
        assert read_started.wait(timeout=10), "Capture did not reach its status read"
        clock[0] += timedelta(seconds=30)
        status(tmp_path, snapshot=first, last_attempt_at=timestamp(clock[0]-timedelta(seconds=1)),
               last_success_at=timestamp(clock[0]), last_change_at=timestamp(clock[0]))
    finally:
        resume_read.set()
        worker.join(timeout=10)
    assert not worker.is_alive() and len(captures) == 1
    after = captures[0]
    assert after.state == "ready" and after.now == clock[0]
    assert after.status.last_success_at == timestamp(clock[0])
    assert after.dataset.fingerprint == before.dataset.fingerprint
    assert registry._envelope(after)["poll_age_seconds"] == 0
    # A real source timestamp after the post-read clock remains forbidden.
    status(tmp_path, snapshot=first, last_success_at=timestamp(clock[0]+timedelta(seconds=1)))
    future = registry.capture("football-data")
    assert future.state == "invalid_publication" and future.error == "future_timestamp"
    assert future.dataset.fingerprint == before.dataset.fingerprint and future.serving_last_good
    registry.close()


def test_provider_isolation_pending_empty_and_unavailable_detail(tmp_path):
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    with client(registry) as api:
        health = api.get("/live/health").json()
        assert {p["status"] for p in health["providers"]} == {"not_connected"}
        status(tmp_path)
        waiting = api.get("/live/matches", params={"provider": "football-data"}).json()
        assert waiting["status"] == "awaiting_credentials" and waiting["rows"] == []
        assert waiting["dataset_version"] is None and not waiting["snapshot_available"]
        assert api.get("/live/matches/no-match", params={"provider": "football-data"}).status_code == 503
        status(tmp_path, status="empty", last_success_at=timestamp(NOW))
        assert api.get("/live/matches", params={"provider": "football-data"}).json()["status"] == "empty"
        football = publish(tmp_path)
        valorant = publish(tmp_path, "pandascore")
        status(tmp_path, snapshot=football)
        status(tmp_path, "pandascore", valorant)
        for provider, sport in [("football-data", "football"), ("pandascore", "valorant")]:
            body = api.get("/live/matches", params={"provider": provider}).json()
            assert body["provider"] == provider and body["rows"][0]["sport"] == sport
            assert body["data_kind"] == "api" and body["predictions_available"] is False
        wrong = api.get("/live/matches/football-data:test:one", params={"provider": "pandascore"})
        assert wrong.status_code == 404 and wrong.json()["provider"] == "pandascore"
        update = api.get("/live/updates").json()
        assert set(update["revision_vector"]) == {"football-data", "pandascore"}
        assert update["transport"] == "client_polling" and update["in_game_round_feed"] is False
        assert api.get("/live/matches").status_code == 422
        assert api.get("/live/matches", params={"provider": "synthetic"}).status_code == 422


def test_degraded_quota_and_expired_poll_keep_version_and_distinguish_age(tmp_path):
    snapshot = publish(tmp_path)
    status(tmp_path, snapshot=snapshot)
    clock = [NOW]
    registry = LiveRegistry(tmp_path, clock=lambda: clock[0])
    before = registry.matches("football-data")
    status(tmp_path, snapshot=snapshot, status="degraded", last_error_code="network_timeout")
    failed = registry.matches("football-data")
    assert failed["status"] == "degraded" and failed["serving_last_good"]
    assert failed["last_error_code"] == "network_timeout"
    assert failed["stale"] and failed["poll_age_seconds"] == 10
    assert failed["dataset_version"] == before["dataset_version"] and failed["rows"] == before["rows"]
    status(tmp_path, snapshot=snapshot, status="quota_limited", last_error_code="quota_exhausted")
    limited = registry.provider_health("football-data")
    assert limited["status"] == "quota_limited" and limited["stale"]
    status(tmp_path, snapshot=snapshot)
    assert not registry.provider_health("football-data")["stale"]
    clock[0] += timedelta(minutes=5)
    status(tmp_path, snapshot=snapshot)
    stale = registry.provider_health("football-data")
    assert stale["status"] == "stale" and stale["poll_age_seconds"] == 310
    assert stale["cutoff"] == timestamp(NOW-timedelta(hours=1))
    (tmp_path / "football-data/snapshots/LIVE_STATUS.json").unlink()
    missing = registry.matches("football-data")
    assert missing["status"] == "not_connected" and missing["serving_last_good"]
    assert missing["producer_status"] is None and missing["request_budget"] is None
    assert missing["rows"] == before["rows"]


@pytest.mark.parametrize("bad", [
    {"latest_snapshot": "../private"},
    {"latest_snapshot": "C:\\secret"},
    {"last_success_at": ""},
    {"last_success_at": "2026-10-06T14:00:01Z"},
    {"last_success_at": "2026-10-06T14:00:00"},
    {"poll_counts": dict(attempted=1, succeeded=1, failed=1, awaiting_credentials=0,
                         quota_limited=0, interrupted=0)},
    {"poll_counts": dict(attempted=2, succeeded=0, failed=0, awaiting_credentials=1,
                         quota_limited=1, interrupted=1)},
    {"poll_counts": dict(attempted=True, succeeded=1, failed=0, awaiting_credentials=0,
                         quota_limited=0, interrupted=0)},
    {"last_error_code": "PRIVATE_TEST_TOKEN_DO_NOT_EXPOSE"},
    {"unexpected_token": "PRIVATE_TEST_TOKEN_DO_NOT_EXPOSE"},
])
def test_bad_status_retains_last_good_and_never_exposes_source_values(tmp_path, bad):
    snapshot = publish(tmp_path)
    status(tmp_path, snapshot=snapshot)
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    before = registry.matches("football-data")
    status(tmp_path, snapshot=snapshot, **bad)
    after = registry.matches("football-data")
    assert after["status"] == "invalid_publication" and after["serving_last_good"]
    assert after["producer_status"] is None and after["request_budget"] is None
    assert after["rows"] == before["rows"] and after["dataset_version"] == before["dataset_version"]
    assert "PRIVATE_TEST_TOKEN" not in json.dumps(after)


@pytest.mark.parametrize("change", [
    {"data_kind": "synthetic", "providers": ["synthetic"]},
    {"providers": ["football-data", "pandascore"]},
    {"generated_at": "2026-10-06T14:01:00Z"},
    {"as_of": "2026-10-06T14:01:00Z", "generated_at": "2026-10-06T14:02:00Z"},
])
def test_invalid_candidate_provenance_or_publication_clock_cannot_replace_dataset(tmp_path, change):
    first = publish(tmp_path)
    status(tmp_path, snapshot=first)
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    original = registry.matches("football-data")
    bad = publish(tmp_path, rows=[match(revision=2)], manifest_changes=change)
    status(tmp_path, snapshot=bad)
    after = registry.matches("football-data")
    assert after["status"] == "invalid_publication"
    assert after["snapshot_fingerprint"] == original["snapshot_fingerprint"]
    assert after["rows"] == original["rows"]


def test_missing_snapshot_and_oversized_status_are_explicit_invalid_publications(tmp_path):
    first = publish(tmp_path)
    status(tmp_path, snapshot=first)
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    before = registry.matches("football-data")
    status(tmp_path, snapshot=Path("snapshot-1111111111111111-00000001"))
    absent = registry.matches("football-data")
    assert absent["status"] == "invalid_publication" and absent["publication_error_code"] == "snapshot_missing"
    path = tmp_path / "football-data/snapshots/LIVE_STATUS.json"
    path.write_bytes(b" " * 65537)
    assert registry.matches("football-data")["rows"] == before["rows"]
    assert registry.provider_health("football-data")["status"] == "invalid_publication"


def test_typed_rows_and_future_availability_are_rejected_but_upcoming_kickoff_is_allowed(tmp_path):
    upcoming = match(status="scheduled", completed_at=None, score_a=None, score_b=None,
                     start_time=timestamp(NOW+timedelta(days=4)))
    valid = publish(tmp_path, rows=[upcoming])
    status(tmp_path, snapshot=valid)
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    assert registry.matches("football-data")["rows"][0]["status"] == "scheduled"
    wrong_type = publish(tmp_path, rows=[match(revision=2, score_a=2.0)])
    status(tmp_path, snapshot=wrong_type)
    assert registry.matches("football-data")["status"] == "invalid_publication"
    wrong_clock = publish(tmp_path, rows=[match(revision=3, observed_at=timestamp(NOW+timedelta(days=1)))])
    status(tmp_path, snapshot=wrong_clock)
    assert registry.matches("football-data")["status"] == "invalid_publication"
    assert registry.matches("football-data")["rows"][0]["status"] == "scheduled"


def test_combined_filters_before_pagination_and_literal_search_have_bounded_scope(tmp_path):
    dataset = publish(tmp_path, rows=[
        match(ident="one", start_time="2026-10-04T23:30:00-02:00", completed_at="2026-10-05T06:00:00Z"),
        match(ident="two", competition="TEST ONLY Other", start_time="2026-10-04T01:00:00Z"),
        match(ident="three", status="scheduled", completed_at=None, score_a=None, score_b=None,
              start_time="2026-10-08T01:00:00Z", team_a_id="football-data:test:c", team_a="TEST ONLY Cedar"),
    ])
    status(tmp_path, snapshot=dataset)
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    with client(registry) as api:
        params = dict(provider="football-data", competition="TEST ONLY Original Competition", status="finished",
                      team_id="football-data:test:a", search="mApLe", date_from="2026-10-05", date_to="2026-10-05", limit=1)
        response = api.get("/live/matches", params=params).json()
        assert response["total"] == 1 and len(response["rows"]) == 1
        assert response["rows"][0]["match_id"] == "football-data:test:one"
        assert response["rows"][0]["start_time"] == "2026-10-05T01:30:00.000000Z"
        assert api.get("/live/matches", params=dict(params, offset=1)).json()["rows"] == []
        assert api.get("/live/matches", params=dict(provider="football-data", search="' OR 1=1 --")).json()["total"] == 0
        page = api.get("/live/matches", params=dict(provider="football-data", order="asc", limit=1, offset=1)).json()
        assert page["total"] == 3 and page["rows"][0]["match_id"] == "football-data:test:one"
        assert api.get("/live/matches", params=dict(provider="football-data", limit=101)).status_code == 422
        assert api.get("/live/matches", params=dict(provider="football-data", offset=100001)).status_code == 422
        assert api.get("/live/matches", params=dict(provider="football-data", date_from="2026-10-06", date_to="2026-10-05")).status_code == 400
        assert api.get("/live/matches", params=dict(provider="football-data", date_to="9999-12-31")).status_code == 400


@pytest.mark.parametrize(("provider", "scope"), [
    ("football-data", dict(kind="competition_list", competition_codes=["pl"], phases=[], pages=1)),
    ("football-data", dict(kind="competition_list", competition_codes=["PL"], phases=[], pages=2)),
    ("pandascore", dict(kind="match_phases", competition_codes=[], phases=["past"], pages=1)),
    ("pandascore", dict(kind="match_phases", competition_codes=[], phases=["past", "upcoming", "running"], pages=11)),
])
def test_status_scope_must_match_the_publication_contract(tmp_path, provider, scope):
    status(tmp_path, provider, publish(tmp_path, provider), source_scope=scope)
    assert LiveRegistry(tmp_path, clock=lambda: NOW).provider_health(provider)["status"] == "invalid_publication"


def test_known_poll_scope_and_legacy_unknown_scope_are_distinct(tmp_path):
    dataset = publish(tmp_path)
    status(tmp_path, snapshot=dataset)
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    assert registry.provider_health("football-data")["freshness_scope"] == "unknown_poll_scope"
    scope = dict(kind="competition_list", competition_codes=["PL", "PD", "BL1", "SA", "FL1", "BSA"], phases=[], pages=1)
    status(tmp_path, snapshot=dataset, source_scope=scope)
    known = registry.provider_health("football-data")
    assert known["freshness_scope"] == "declared_poll_scope" and known["source_scope"] == scope
    expanded = dict(scope, competition_codes=["PL", "PD", "BL1", "SA", "FL1", "BSA", "WC", "CL", "EC", "DED"])
    status(tmp_path, snapshot=dataset, source_scope=expanded)
    assert registry.provider_health("football-data")["source_scope"] == expanded
    for invalid in (["WC/../../"], ["CL\n"], ["Ligue\u00e9"], ["A"]*11):
        status(tmp_path, snapshot=dataset, source_scope=dict(scope, competition_codes=invalid))
        assert registry.provider_health("football-data")["status"] == "invalid_publication"
    status(tmp_path, snapshot=dataset, source_scope=dict(scope, competition_codes=["PL", "PL"]))
    assert registry.provider_health("football-data")["status"] == "invalid_publication"


def test_quota_status_keeps_requests_made_before_a_lower_limit_took_effect(tmp_path):
    dataset = publish(tmp_path)
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    budget = dict(limit=1, window_seconds=60, used=2, remaining=0)
    status(tmp_path, snapshot=dataset, status="quota_limited", last_error_code="quota_exhausted",
           poll_counts=dict(attempted=2, succeeded=1, failed=0, awaiting_credentials=0,
                            quota_limited=1, interrupted=0), request_budget=budget)
    health = registry.provider_health("football-data")
    assert health["status"] == "quota_limited"
    assert health["request_budget"] == budget
    assert registry.capture("football-data").dataset is not None
    for invalid in ({**budget, "used": 11}, {**budget, "remaining": 1}):
        status(tmp_path, snapshot=dataset, request_budget=invalid)
        assert registry.provider_health("football-data")["status"] == "invalid_publication"


def test_selected_lower_request_budget_matches_the_producer_contract(tmp_path):
    dataset = publish(tmp_path)
    status(tmp_path, snapshot=dataset, request_budget=dict(limit=3, window_seconds=60, used=1, remaining=2))
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    health = registry.provider_health("football-data")
    assert health["status"] == "ready" and health["request_budget"] == dict(limit=3, window_seconds=60, used=1, remaining=2)
    for invalid in (dict(limit=11, window_seconds=60, used=1, remaining=10),
                    dict(limit=3, window_seconds=3600, used=1, remaining=2),
                    dict(limit=3, window_seconds=60, used=1, remaining=3)):
        status(tmp_path, snapshot=dataset, request_budget=invalid)
        assert registry.provider_health("football-data")["status"] == "invalid_publication"


def test_symlink_publications_are_never_followed(tmp_path):
    dataset = publish(tmp_path)
    status(tmp_path, snapshot=dataset)
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    original = registry.matches("football-data")
    source = dataset / "gold/matches.parquet"
    parked = tmp_path / "parked.parquet"
    source.replace(parked)
    try:
        source.symlink_to(parked)
    except OSError:
        pytest.skip("This Windows account cannot create symbolic links")
    broken = registry.matches("football-data")
    assert broken["status"] == "invalid_publication" and broken["publication_error_code"] == "unsafe_path"
    assert broken["rows"] == original["rows"]


def test_empty_status_cannot_select_a_snapshot(tmp_path):
    snapshot = publish(tmp_path)
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    status(tmp_path, snapshot=snapshot, status="empty")
    assert registry.provider_health("football-data")["status"] == "invalid_publication"
    status(tmp_path, snapshot=snapshot)
    assert registry.provider_health("football-data")["status"] == "ready"
    status(tmp_path, snapshot=snapshot, status="empty")
    health = registry.provider_health("football-data")
    assert health["status"] == "invalid_publication" and health["serving_last_good"]


def test_durable_poll_id_requires_a_recorded_attempt(tmp_path):
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    status(tmp_path)
    assert registry.provider_health("football-data")["status"] == "awaiting_credentials"
    status(tmp_path, poll_id=1, last_attempt_at=timestamp(NOW))
    assert registry.provider_health("football-data")["status"] == "invalid_publication"

    snapshot = publish(tmp_path)
    status(tmp_path, snapshot=snapshot, poll_id=1)
    assert registry.provider_health("football-data")["status"] == "ready"
    status(tmp_path, snapshot=snapshot, poll_id=1, last_attempt_at=None)
    health = registry.provider_health("football-data")
    assert health["status"] == "invalid_publication" and health["serving_last_good"]


@pytest.mark.parametrize("outcome", ["ready", "empty"])
def test_success_cannot_predate_the_current_attempt(tmp_path, outcome):
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    snapshot = publish(tmp_path) if outcome == "ready" else None
    fields = dict(snapshot=snapshot, status=outcome, poll_id=1, last_error_code=None,
                  last_success_at=timestamp(NOW), last_attempt_at=timestamp(NOW))
    status(tmp_path, **fields)
    assert registry.provider_health("football-data")["status"] == outcome
    fields["last_success_at"] = timestamp(NOW - timedelta(microseconds=1))
    status(tmp_path, **fields)
    assert registry.provider_health("football-data")["status"] == "invalid_publication"


@pytest.mark.parametrize("warm", [False, True])
def test_legacy_manifest_time_is_checked_against_each_capture(tmp_path, warm):
    now = NOW
    status(tmp_path, snapshot=publish(tmp_path, manifest_changes={"generated_at": timestamp(NOW)}))
    registry = LiveRegistry(tmp_path, clock=lambda: now)
    prior = registry.capture("football-data").dataset if warm else None

    # Status clocks are still valid, but the manifest is one second ahead.
    now -= timedelta(seconds=1)
    early = registry.capture("football-data")
    assert early.error == "future_timestamp" and early.state == "invalid_publication"
    assert early.dataset is prior and early.serving_last_good is warm

    now = NOW
    current = registry.capture("football-data")
    assert current.state == "ready" and current.error is None
    assert current.dataset is not None
    if warm:
        assert current.dataset is prior


def test_status_error_cannot_replace_the_cached_snapshot_failure(tmp_path, monkeypatch):
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    status(tmp_path, snapshot=publish(tmp_path))
    good = registry.capture("football-data").dataset
    bad = publish(tmp_path, rows=[match(revision=2)], manifest_changes={"providers": ["pandascore"]})
    status(tmp_path, snapshot=bad)
    assert registry.capture("football-data").error == "snapshot_provider_mismatch"

    with monkeypatch.context() as patch:
        patch.setattr(registry, "_load", lambda *args: pytest.fail("unexpected retry"))
        status(tmp_path, snapshot=bad, last_success_at=timestamp(NOW + timedelta(seconds=1)))
        assert registry.capture("football-data").error == "future_timestamp"
        status(tmp_path, snapshot=bad)
        cached = registry.capture("football-data")
        assert cached.error == "snapshot_provider_mismatch"
        assert cached.serving_last_good and cached.dataset is good

    status(tmp_path, snapshot=publish(tmp_path, rows=[match(revision=3)]))
    recovered = registry.capture("football-data")
    assert recovered.state == "ready" and recovered.dataset is not good
    registry.close()


def test_empty_legacy_poll_cannot_refresh_an_unselected_cached_snapshot(tmp_path):
    snapshot = publish(tmp_path)
    status(tmp_path, snapshot=snapshot)
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    before = registry.matches("football-data")

    scope = dict(kind="competition_list", competition_codes=["PL"], phases=[], pages=1)
    counts = dict(attempted=1, succeeded=1, failed=0, awaiting_credentials=0, quota_limited=0, interrupted=0)
    status(tmp_path, status="empty", source_scope=scope, last_attempt_at=timestamp(NOW),
           last_success_at=timestamp(NOW), poll_counts=counts, last_error_code=None)
    cached = registry.matches("football-data")
    assert cached["status"] == "degraded" and cached["stale"] and cached["serving_last_good"]
    assert cached["rows"] == before["rows"]
    assert cached["last_success_at"] is None and cached["poll_age_seconds"] is None
    assert cached["source_scope"] is None and cached["freshness_scope"] == "unknown_poll_scope"
    assert cached["attempt_scope"] == scope and cached["status_last_success_at"] == timestamp(NOW)

    from arena_copilot.live_publication import export_live_display

    for version in ("arena-live-display-1.0", "arena-live-display-2.0"):
        output = tmp_path / version
        export_live_display(registry, output, now=NOW, schema_version=version)
        health = json.loads((output / "football-data.json").read_text())["health"]
        assert health["stale"] and health["last_success_at"] is None
        assert health["source_scope"] is None and health["attempt_scope"] == scope

    cold = LiveRegistry(tmp_path, clock=lambda: NOW).provider_health("football-data")
    assert cold["status"] == "empty" and cold["poll_age_seconds"] == 0
    status(tmp_path, snapshot=snapshot, source_scope=scope)
    restored = registry.provider_health("football-data")
    assert restored["poll_age_seconds"] == 10 and restored["source_scope"] == scope


@pytest.mark.parametrize("field", ["event_id", "match_id", "competition", "team_a_id", "team_a", "team_b_id", "team_b"])
def test_blank_match_identity_or_label_cannot_replace_verified_rows(tmp_path, field):
    status(tmp_path, snapshot=publish(tmp_path))
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    before = registry.matches("football-data")
    assert before["total"] == 1
    status(tmp_path, snapshot=publish(tmp_path, rows=[match(**{field: "  "})]))
    rejected = registry.matches("football-data")
    assert rejected["status"] == "invalid_publication" and rejected["serving_last_good"]
    assert rejected["rows"] == before["rows"]


def test_distinct_matches_cannot_share_a_source_event(tmp_path):
    first = match()
    second = match(ident="two")
    status(tmp_path, snapshot=publish(tmp_path, rows=[first, second]))
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    before = registry.matches("football-data")
    assert before["total"] == 2

    collision = {**second, "event_id": first["event_id"]}
    status(tmp_path, snapshot=publish(tmp_path, rows=[first, collision]))
    rejected = registry.matches("football-data")
    assert rejected["status"] == "invalid_publication" and rejected["serving_last_good"]
    assert rejected["rows"] == before["rows"]


@pytest.mark.parametrize("field", ["date_from", "date_to"])
@pytest.mark.parametrize("value", [False, 0, NOW, NOW.replace(tzinfo=None)])
def test_invalid_date_filters_fail_before_reading_the_publication(tmp_path, monkeypatch, field, value):
    registry = LiveRegistry(tmp_path, clock=lambda: NOW)
    monkeypatch.setattr(registry, "capture", lambda _: pytest.fail("invalid filter reached capture"))
    with pytest.raises(ValueError, match="date"):
        registry.matches("football-data", **{field: value})
