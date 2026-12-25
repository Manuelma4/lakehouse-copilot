import hashlib
import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient

from arena_copilot import analytics
from arena_copilot.agent import Copilot, MODEL_LOCK, forecast_display, validate_forecast_percentages
from arena_copilot.api import create_app
from arena_copilot.analytics import public_snapshot
from arena_copilot.snapshot import default_fixture, snapshot_fingerprint, validate_snapshot


def test_web_queries_have_correct_scope_counts_and_parameterized_filters(tmp_path):
    agent = Copilot(default_fixture(), tmp_path)
    with TestClient(create_app(agent)) as client:
        assert client.get("/matches").json()["total"] == 600
        first = client.get("/matches?limit=5&offset=0").json()
        second = client.get("/matches?limit=5&offset=5").json()
        assert {m["match_id"] for m in first["rows"]}.isdisjoint(m["match_id"] for m in second["rows"])
        assert first["total"] == 600 and first["snapshot_fingerprint"]
        football = client.get("/overview?sport=football").json()
        assert football["summary"]["total_matches"] == 300
        assert football["summary"]["completed_matches"] == 296
        assert football["summary"]["predictions"] == 4
        assert client.get("/teams?team_name=%27%20OR%201%3D1%20--").json()["rows"] == []
        assert all(r["sport"] == "valorant" for r in client.get("/predictions?sport=valorant").json()["rows"])
        assert client.get("/matches?limit=1001").status_code == 422
        assert client.get("/matches?sport=hockey").status_code == 422
        assert client.get("/quality").json()["incidents"]


def test_matches_accept_the_last_calendar_day_as_an_upper_bound(tmp_path):
    agent = Copilot(default_fixture(), tmp_path)
    with TestClient(create_app(agent), raise_server_exceptions=False) as client:
        default = client.get("/matches?limit=2").json()
        query = client.get("/matches?date_to=9999-12-31&limit=2")
        assert query.status_code == 200
        assert query.json()["total"] == default["total"] == 600
        assert query.json()["rows"] == default["rows"]

        last_day = client.get("/matches?date_from=9999-12-31&date_to=9999-12-31")
        assert last_day.status_code == 200
        assert last_day.json()["total"] == 0


def test_team_pages_preserve_filtered_total_and_order(tmp_path):
    agent = Copilot(default_fixture(), tmp_path)
    with TestClient(create_app(agent)) as client:
        all_football = client.get("/teams?sport=football").json()
        first = client.get("/teams?sport=football&limit=3").json()
        second = client.get("/teams?sport=football&limit=3&offset=3").json()
        end = client.get("/teams?sport=football&limit=3&offset=8").json()
        assert first["rows"] == all_football["rows"][:3]
        assert second["rows"] == all_football["rows"][3:6]
        assert end["rows"] == []
        assert first["total"] == second["total"] == end["total"] == all_football["total"] == 8
        assert second["limit"] == 3 and second["offset"] == 3
        assert client.get("/teams?limit=1001").status_code == 422
        assert client.get("/teams?offset=-1").status_code == 422


def test_team_order_breaks_cross_sport_ties(tmp_path):
    gold = tmp_path / "gold"
    gold.mkdir()
    pq.write_table(pa.table({
        "sport": ["valorant", "football"],
        "team_id": ["same", "same"],
        "win_rate": [0.5, 0.5],
    }), gold / "team_stats.parquet")

    first, total = analytics.table_rows(tmp_path, "team_stats", limit=1)
    second, _ = analytics.table_rows(tmp_path, "team_stats", limit=1, offset=1)

    assert total == 2
    assert [first[0]["sport"], second[0]["sport"]] == ["football", "valorant"]


def test_public_export_is_complete_and_refuses_api_data(tmp_path):
    agent = Copilot(default_fixture(), tmp_path)
    payload = public_snapshot(agent)
    assert len(payload["matches"]) == 600 and len(payload["teams"]) == 16
    assert len(payload["competitions"]) == 6
    agent.manifest = dict(agent.manifest, data_kind="api", providers=["pandascore"])
    with pytest.raises(ValueError, match="synthetic"):
        public_snapshot(agent)
    agent.close()


@pytest.mark.parametrize("section", ["team rows", "competitions"])
def test_public_export_rejects_partial_collections_without_replacing_asset(tmp_path, monkeypatch, section):
    agent = Copilot(default_fixture(), tmp_path / "state")
    output = tmp_path / "snapshot.json"
    output.write_text("previous export", encoding="utf-8")
    if section == "team rows":
        table_rows = analytics.table_rows

        def limited_teams(snapshot, table, **kwargs):
            rows, total = table_rows(snapshot, table, **kwargs)
            return rows, total + (table == "team_stats" and kwargs.get("limit") == 5000)

        monkeypatch.setattr(analytics, "table_rows", limited_teams)
    else:
        competitions = analytics.SportsCatalog.competitions

        def limited_competitions(catalog, **kwargs):
            page = competitions(catalog, **kwargs)
            return dict(page, total=page["total"] + 1)

        monkeypatch.setattr(analytics.SportsCatalog, "competitions", limited_competitions)

    try:
        with pytest.raises(ValueError, match=section):
            analytics.write_public_snapshot(agent, output)
        assert output.read_text(encoding="utf-8") == "previous export"
    finally:
        agent.close()


def test_snapshot_prediction_comparison_uses_utc_instants(tmp_path):
    root = tmp_path / "snapshot"
    shutil.copytree(default_fixture(), root)
    path = root / "predictions.json"
    predictions = json.loads(path.read_text())
    # The same as-of expressed in UTC+2 sorts differently as text.
    instant = datetime.fromisoformat(predictions[0]["as_of"].replace("Z", "+00:00"))
    from datetime import timezone
    predictions[0]["as_of"] = instant.astimezone(timezone(timedelta(hours=2))).isoformat()
    path.write_text(json.dumps(predictions))
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    before = snapshot_fingerprint(manifest)
    manifest["files"]["predictions.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    assert validate_snapshot(root)["dataset_version"] == manifest["dataset_version"]
    assert snapshot_fingerprint(manifest) != before


def test_forecast_percentage_inconsistent_with_tool_is_rejected(tmp_path, monkeypatch):
    agent = Copilot(default_fixture(), tmp_path)
    def model(*args, **kwargs):
        return {"message": {"content": json.dumps(dict(answer="Echo Division has a 99.99% win probability.",
            citation_ids=["predictions.json"], abstained=False))}}
    monkeypatch.setattr(agent, "_chat", model)
    result = agent.ask("Predict synthetic:valorant:000599")
    assert result["abstained"] and result["tool_results"][0]["rows"]
    agent.close()


def test_model_busy_queue_returns_429_without_generation(tmp_path, monkeypatch):
    agent = Copilot(default_fixture(), tmp_path)
    def model(*args, **kwargs):
        raise AssertionError("Busy model must not be invoked")
    monkeypatch.setattr(agent, "_chat", model)
    MODEL_LOCK.acquire()
    try:
        with TestClient(create_app(agent)) as client:
            result = client.post("/chat", json={"question": "Predict synthetic:valorant:000599"})
            assert result.status_code == 429
            assert result.headers["retry-after"] == "5"
    finally:
        MODEL_LOCK.release()


def test_precise_cited_forecast_is_accepted(tmp_path, monkeypatch):
    agent = Copilot(default_fixture(), tmp_path)
    def model(*args, **kwargs):
        return {"message": {"content": json.dumps(dict(
            answer="Zero Latitude: 33.71%; Echo Division: 66.29%. Synthetic and uncalibrated.",
            citation_ids=["predictions.json"], abstained=False))}}
    monkeypatch.setattr(agent, "_chat", model)
    response = agent.ask("Predict synthetic:valorant:000599")
    assert not response["abstained"]
    assert response["citations"][0]["id"] == "predictions.json"
    agent.close()


def test_graph_checkpoint_survives_new_agent_instance(tmp_path):
    agent = Copilot(default_fixture(), tmp_path)
    response = agent.ask("Show VALORANT team win rates", mode="evidence")
    config = {"configurable": {"thread_id": response["trace_id"]}}
    agent.close()
    restarted = Copilot(default_fixture(), tmp_path)
    state = restarted.graph.get_state(config)
    assert state.values["question"] == "Show VALORANT team win rates"
    assert state.values["answer"] == response["answer"] and not state.next
    restarted.close()


def test_public_export_preserves_the_asset_after_a_partial_write(tmp_path, monkeypatch):
    output = tmp_path / "snapshot.json"
    previous = b'{"previous":true}\n'
    output.write_bytes(previous)
    monkeypatch.setattr(analytics, "public_snapshot", lambda agent: {"verified": True})
    write_text = Path.write_text

    def interrupted(path, content, **kwargs):
        write_text(path, content[:8], **kwargs)
        raise OSError("incomplete export")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", interrupted)
        with pytest.raises(OSError, match="incomplete export"):
            analytics.write_public_snapshot(None, output)

    assert output.read_bytes() == previous
    assert list(tmp_path.iterdir()) == [output]
    assert analytics.write_public_snapshot(None, output) == {"verified": True}
    assert output.read_bytes() == b'{"verified": true}\n'
    assert list(tmp_path.iterdir()) == [output]


def test_forecast_display_disambiguates_identical_outcome_labels():
    forecast = {"team_a": "Draw", "team_b": "DRAW", "probabilities": {"a": 0.6, "draw": 0.1, "b": 0.3}}
    assert forecast_display(forecast) == {"Team A (Draw)": "60.00%", "Draw": "10.00%", "Team B (DRAW)": "30.00%"}
    evidence = [{"tool": "get_prediction", "rows": [forecast]}]
    validate_forecast_percentages("Team A (Draw): 60.00%; Draw: 10.00%; Team B (DRAW): 30.00%.", evidence)
    with pytest.raises(ValueError, match="inconsistent percentage"):
        validate_forecast_percentages("Draw: 60.00%", evidence)


@pytest.mark.parametrize("extra", [".5%", "9e1%", "about90 %", "1.2.3%"])
def test_unverified_percentage_cannot_hide_beside_a_valid_forecast(extra):
    forecast = {"team_a": "Club", "team_b": "City", "probabilities": {"a": 0.4, "b": 0.6}}
    evidence = [{"tool": "get_prediction", "rows": [forecast]}]
    validate_forecast_percentages("Club: 40.00 % and City: 60%", evidence)
    for answer in (extra, f"Club: 40.00% and City: {extra}"):
        with pytest.raises(ValueError, match="identify its outcome"):
            validate_forecast_percentages(answer, evidence)


def test_forecast_validation_uses_the_most_specific_team_name():
    forecast = {"team_a": "Sporting Club", "team_b": "Club", "probabilities": {"a": 0.4, "b": 0.6}}
    evidence = [{"tool": "get_prediction", "rows": [forecast]}]
    validate_forecast_percentages("Sporting Club: 40.00%; Club: 60.00%.", evidence)
    with pytest.raises(ValueError, match="inconsistent percentage"):
        validate_forecast_percentages("Sporting Club: 60.00%", evidence)


def test_ambiguous_names_reach_chat_as_distinct_verified_labels(tmp_path, monkeypatch):
    agent = Copilot(default_fixture(), tmp_path)
    actual = agent.tools.call

    def tools(name, args):
        value = actual(name, args)
        if name == "get_prediction":
            value["rows"] = [dict(value["rows"][0], team_a="Same", team_b="SAME")]
        return value

    def model(messages, **_kwargs):
        prompt = messages[0]["content"]
        assert '"Team A (Same)": "33.71%"' in prompt
        assert '"Team B (SAME)": "66.29%"' in prompt
        return {"message": {"content": json.dumps(dict(
            answer="Team A (Same): 33.71%; Team B (SAME): 66.29%. Synthetic and uncalibrated.",
            citation_ids=["predictions.json"], abstained=False))}}

    monkeypatch.setattr(agent.tools, "call", tools)
    monkeypatch.setattr(agent, "_chat", model)
    try:
        response = agent.ask("Predict synthetic:valorant:000599")
        assert not response["abstained"]
        assert response["citations"][0]["id"] == "predictions.json"
    finally:
        agent.close()
