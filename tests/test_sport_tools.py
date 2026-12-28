import json

import httpx
import pytest

from arena_copilot.agent import Copilot, tool_excerpt
from arena_copilot.snapshot import default_fixture
from arena_copilot.tools import Tools


def test_typed_competition_tool_uses_canonical_name_and_id():
    tools = Tools(default_fixture())
    matches = tools.call("list_matches", {"sport": "valorant", "competition_name": "Atlantic Circuit"})
    assert matches["rows"] and all(r["competition"] == "Atlantic Circuit" for r in matches["rows"])
    key = matches["rows"][0]["competition_id"]
    result = tools.call("get_competition", {"competition_id": key})
    row = result["rows"][0]
    assert result["source"] == "gold/matches.parquet"
    assert row["competition"]["match_count"] == 100
    assert row["competition"]["score_unit"] == "maps" and row["teams_total"] == 8
    assert all(t["points"] is None for t in row["table"])
    assert tools.call("list_matches", {"competition_name": "' OR 1=1 --"})["rows"] == []
    with pytest.raises(ValueError):
        tools.call("get_competition", {"competition_id": key, "sql": "DROP TABLE matches"})
    with pytest.raises(ValueError):
        tools.call("get_competition", {"competition_id": "invalid-key"})


def test_match_context_tool_is_bounded_and_uses_history():
    row = Tools(default_fixture()).call("get_match_context", {"match_id": "synthetic:football:000598"})
    assert row["source"] == "gold/match_history.parquet" and len(row["rows"]) == 1
    context = row["rows"][0]
    assert context["match"]["score_a"] is None and context["match"]["score_unit"] == "goals"
    assert context["history_basis"] == "observation_history"
    assert context["form_a"]["played"] <= 5 and context["form_b"]["played"] <= 5
    assert context["head_to_head"]["total"] >= 0
    with pytest.raises(ValueError):
        Tools(default_fixture()).call("get_match_context", {"match_id": "synthetic:football:999999"})


def test_evidence_agent_resolves_one_named_competition_and_abstains_on_ambiguity(tmp_path):
    agent = Copilot(default_fixture(), tmp_path)
    response = agent.ask("Show the Harbor League competition standings", mode="evidence")
    assert not response["abstained"]
    assert response["tool_results"][0]["tool"] == "get_competition"
    assert all(r["points"] == r["wins"] * 3 + r["draws"]
               for r in response["tool_results"][0]["rows"][0]["table"])
    assert agent.ask("Show all event standings", mode="evidence")["abstained"]
    context = agent.ask("Read the form for synthetic:valorant:000599", mode="evidence")
    assert context["tool_results"][0]["tool"] == "get_match_context" and not context["abstained"]
    agent.close()


@pytest.mark.parametrize("native_route", [False, True])
@pytest.mark.parametrize("swapped", [False, True])
def test_forecast_outcome_association_on_direct_and_native_routes(tmp_path, monkeypatch, native_route, swapped):
    agent = Copilot(default_fixture(), tmp_path)
    requested = False

    def chat(messages, tools=None, output_schema=None):
        nonlocal requested
        if tools:
            if not requested:
                requested = True
                return {"message": {"role": "assistant", "tool_calls": [{"function": {
                    "name": "get_prediction", "arguments": {"match_id": "synthetic:valorant:000599"}}}]}}
            return {"message": {"role": "assistant", "content": "Read the stored forecast."}}
        values = ("66.29", "33.71") if swapped else ("33.71", "66.29")
        return {"message": {"content": json.dumps({
            "answer": f"Zero Latitude: {values[0]}%; Echo Division: {values[1]}%. Synthetic and uncalibrated.",
            "citation_ids": ["predictions.json"], "abstained": False})}}

    monkeypatch.setattr(agent, "_chat", chat)
    monkeypatch.setattr(agent, "model_digest", lambda: "test-model")
    question = "Explain the VALORANT forecast" if native_route else "Predict synthetic:valorant:000599"
    response = agent.ask(question, mode="ollama")
    assert response["abstained"] is swapped
    assert response["metrics"]["tool_calls"] == 1
    assert response["tool_results"][0]["tool"] == "get_prediction"
    agent.close()


def test_nested_competition_excerpt_respects_budget_without_mutating_evidence():
    tools = Tools(default_fixture())
    ident = tools.call("list_matches", {"sport": "football", "competition_name": "Harbor League"})["rows"][0]["competition_id"]
    result = tools.call("get_competition", {"competition_id": ident})
    original = json.dumps(result)
    assert len(original) > 1600
    excerpt = tool_excerpt(result)
    assert len(json.dumps(excerpt)) <= 1600 and excerpt["truncated"]
    assert excerpt["source"] == result["source"] and len(excerpt["rows"]) == 1
    assert excerpt["rows"][0]["table"]
    assert json.dumps(result) == original


def test_generative_match_context_is_preselected_before_model_planning(tmp_path, monkeypatch):
    agent = Copilot(default_fixture(), tmp_path)
    calls = []

    def chat(messages, tools=None, output_schema=None):
        calls.append(messages)
        assert tools is None and output_schema
        assert '"tool": "get_match_context"' in messages[0]["content"]
        assert '"history_basis": "observation_history"' in messages[0]["content"]
        return {"message": {"content": json.dumps({"answer": "The form uses recorded pre-match history.",
                "citation_ids": ["gold/match_history.parquet"], "abstained": False})}, "eval_count": 12}

    monkeypatch.setattr(agent, "_chat", chat)
    monkeypatch.setattr(agent, "model_digest", lambda: "test-model")
    result = agent.ask("Describe pre-match form for synthetic:football:000590", mode="ollama")
    assert not result["abstained"] and result["metrics"]["tool_calls"] == 1 and len(calls) == 1
    assert result["tool_results"][0]["tool"] == "get_match_context"
    unknown = agent.ask("Describe pre-match form for synthetic:football:999999", mode="ollama")
    assert unknown["abstained"] and unknown["metrics"]["generated_tokens"] == 0 and len(calls) == 1
    agent.close()


@pytest.mark.parametrize(("status", "payload", "expected"), [
    (200, {"models": None}, None),
    (200, {"models": [None, {"name": "local:latest", "digest": 42}]}, None),
    (503, {"models": [{"name": "local:latest", "digest": "stale"}]}, None),
    (200, {"models": [None, {"name": "local:latest", "digest": "sha256:example"}]}, "sha256:example"),
])
def test_model_digest_is_optional_metadata(tmp_path, monkeypatch, status, payload, expected):
    def tags(url, timeout):
        assert url.endswith("/api/tags")
        return httpx.Response(status, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", tags)
    agent = Copilot(default_fixture(), tmp_path)
    agent.model = "local:latest"
    try:
        assert agent.model_digest() == expected
    finally:
        agent.close()


def test_list_matches_orders_mixed_offsets_by_instant(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    gold = tmp_path / "gold"
    gold.mkdir()
    pq.write_table(pa.Table.from_pylist([
        {"match_id": "early", "start_time": "2026-04-04T12:15:00+02:00", "sport": "football",
         "competition": "Fixture League"},
        {"match_id": "later-b", "start_time": "2026-04-04T10:30:00Z", "sport": "football",
         "competition": "Fixture League"},
        {"match_id": "later-a", "start_time": "2026-04-04T05:30:00-05:00", "sport": "football",
         "competition": "Fixture League"},
    ]), gold / "matches.parquet")

    rows = Tools(tmp_path).call("list_matches", {"sport": "football"})["rows"]
    assert [row["match_id"] for row in rows] == ["later-a", "later-b", "early"]
    assert rows[0]["start_time"] == "2026-04-04T05:30:00-05:00"


@pytest.mark.parametrize("expired", [False, True])
def test_snapshot_trace_digest_respects_request_budget(tmp_path, monkeypatch, expired):
    import time

    from arena_copilot.agent import DEADLINE

    agent = Copilot(default_fixture(), tmp_path)
    digests = []

    def result(*args, **kwargs):
        if expired:
            DEADLINE.set(time.monotonic() - 1)
        return dict(answer="Fixture answer", citation_ids=[], evidence=[], calls=0, tokens=4, abstained=True)

    def digest():
        digests.append(True)
        return "fixture-digest"

    monkeypatch.setattr(agent.graph, "invoke", result)
    monkeypatch.setattr(agent, "model_digest", digest)
    try:
        response = agent.ask("Describe the fixture")
        assert response["answer"] == "Fixture answer"
        assert response["model_digest"] == (None if expired else "fixture-digest")
        assert digests == ([] if expired else [True])
        assert DEADLINE.get() is None
    finally:
        agent.close()


@pytest.mark.parametrize("payload", [
    {"message": None},
    {"message": {"tool_calls": "invalid"}},
    {"message": {"tool_calls": [{"function": None}]}},
    {"message": {"tool_calls": [{"function": {"arguments": {}}}]}},
    {"message": {"tool_calls": [{"function": {"name": [], "arguments": {}}}]}},
    {"message": {"content": "Fixture"}, "eval_count": None},
])
def test_malformed_chat_reply_is_a_backend_failure(tmp_path, monkeypatch, payload):
    from fastapi.testclient import TestClient

    from arena_copilot.api import create_app

    response = httpx.Response(200, json=payload, request=httpx.Request("POST", "http://unused/api/chat"))
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: response)
    agent = Copilot(default_fixture(), tmp_path)
    with TestClient(create_app(agent), raise_server_exceptions=False) as client:
        result = client.post("/chat", json={"question": "List football evidence", "mode": "ollama"})
        assert result.status_code == 503
        assert "Model returned an invalid chat response" in result.json()["detail"]
        assert client.get("/health").status_code == 200


def test_team_stat_ties_use_sport_when_team_ids_are_shared(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    gold = tmp_path / "gold"
    gold.mkdir()
    rows = [{"sport": sport, "team_id": "shared-id", "team_name": "Fixture Team", "win_rate": 0.5}
            for sport in ("valorant", "football")]
    for physical_order in (rows, list(reversed(rows))):
        pq.write_table(pa.Table.from_pylist(physical_order), gold / "team_stats.parquet")
        response = Tools(tmp_path).call("get_team_stats", {})
        assert [row["sport"] for row in response["rows"]] == ["football", "valorant"]


@pytest.mark.parametrize(("failure", "status"), [(httpx.ReadTimeout, 504), (httpx.ConnectError, 503)])
def test_hybrid_search_reports_transport_failures_by_kind(tmp_path, monkeypatch, failure, status):
    from fastapi.testclient import TestClient

    from arena_copilot.api import create_app

    agent = Copilot(default_fixture(), tmp_path)
    search = agent.retriever.search

    def failing_search(question, **options):
        if options["model"]:
            raise failure("fixture transport failure")
        return search(question, **options)

    monkeypatch.setattr(agent.retriever, "search", failing_search)
    with TestClient(create_app(agent)) as client:
        question = {"question": "List football evidence", "mode": "evidence"}
        hybrid = client.post("/chat", json=dict(question, retrieval="hybrid"))
        assert hybrid.status_code == status
        if status == 504:
            assert "timed out" in hybrid.json()["detail"]
        assert client.post("/chat", json=dict(question, retrieval="lexical")).status_code == 200


def test_duplicate_model_fields_cannot_override_tool_calls_or_abstention(tmp_path, monkeypatch):
    from arena_copilot.agent import ModelUnavailable

    agent = Copilot(default_fixture(), tmp_path)
    try:
        body = '{"message":{"tool_calls":[{"function":{"name":"first","name":"second"}}]}}'
        reply = httpx.Response(200, content=body, request=httpx.Request("POST", "http://unused/api/chat"))
        monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: reply)
        with pytest.raises(ModelUnavailable):
            agent._chat([])

        tags = '{"models":[{"name":"local:latest","digest":"first","digest":"second"}]}'
        agent.model = "local:latest"
        monkeypatch.setattr(httpx, "get", lambda url, **kw: httpx.Response(
            200, content=tags, request=httpx.Request("GET", url)))
        assert agent.model_digest() is None

        content = ('{"answer":"Fixture","citation_ids":["gold/match_history.parquet"],'
                   '"abstained":true,"abstained":false}')
        monkeypatch.setattr(agent, "_chat", lambda *args, **kw: {"message": {"content": content}})
        result = agent.ask("Describe pre-match form for synthetic:football:000590", mode="ollama")
        assert result["abstained"] and not result["citations"]
    finally:
        agent.close()


def test_snapshot_answers_must_match_the_complete_output_schema(tmp_path, monkeypatch):
    agent = Copilot(default_fixture(), tmp_path)
    question = "Describe pre-match form for synthetic:football:000590"
    monkeypatch.setattr(agent, "model_digest", lambda: None)
    try:
        for changes in ({"answer": "  "}, {"answer": "x" * 4001}, {"unverified": True},
                        {"answer": "\ud800"}, {"answer": "\U0001f600"}, {"answer": "x" * 4000}):
            payload = {"answer": "Fixture", "citation_ids": ["gold/match_history.parquet"],
                       "abstained": False, **changes}
            monkeypatch.setattr(agent, "_chat", lambda *args, **kw: {"message": {"content": json.dumps(payload)}})
            result = agent.ask(question, mode="ollama")
            if len(payload["answer"]) == 4000 or payload["answer"] == "\U0001f600":
                assert not result["abstained"] and result["answer"] == payload["answer"]
            else:
                assert result["abstained"] and not result["citations"]
    finally:
        agent.close()


def test_excessive_model_nesting_preserves_each_endpoint_error_contract(tmp_path, monkeypatch):
    from arena_copilot.agent import ModelUnavailable
    from arena_copilot.retrieval import EmbeddingResponseError, embed

    body = "[" * 5000 + "0" + "]" * 5000

    def reply(url, **kwargs):
        return httpx.Response(200, content=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", reply)
    monkeypatch.setattr(httpx, "get", reply)
    agent = Copilot(default_fixture(), tmp_path)
    try:
        assert agent.model_digest() is None
        with pytest.raises(ModelUnavailable):
            agent._chat([])
        with pytest.raises(EmbeddingResponseError):
            embed(["fixture"], "http://unused", "nomic")
    finally:
        agent.close()


@pytest.mark.parametrize(("digests", "expected"), [
    (["first", "second"], None),
    (["second", "first"], None),
    (["same", "same"], "same"),
    (["   "], None),
    (["broken\ud800"], None),
])
def test_model_digest_requires_unambiguous_printable_metadata(tmp_path, monkeypatch, digests, expected):
    def tags(url, timeout):
        models = [{"name": "local:latest", "digest": value} for value in digests]
        models.append({"name": "other", "digest": "unrelated"})
        return httpx.Response(200, content=json.dumps({"models": models}), request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", tags)
    agent = Copilot(default_fixture(), tmp_path)
    agent.model = "local:latest"
    try:
        assert agent.model_digest() == expected
    finally:
        agent.close()


@pytest.mark.parametrize("function", [
    {"name": "list_matches", "arguments": []},
    {"name": "list_matches", "arguments": {"sport": "\ud800"}},
    {"name": "list_matches", "arguments": {"limit": float("nan")}},
    {"name": "bad\udc00", "arguments": {}},
])
def test_unusable_tool_calls_stop_before_dispatch(tmp_path, monkeypatch, function):
    from arena_copilot.agent import ModelUnavailable

    payload = {"message": {"tool_calls": [{"function": function}]}}
    reply = httpx.Response(200, content=json.dumps(payload), request=httpx.Request("POST", "http://unused"))
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: reply)
    agent = Copilot(default_fixture(), tmp_path)
    monkeypatch.setattr(agent.tools, "call", lambda *_: pytest.fail("invalid tool call reached dispatch"))
    try:
        with pytest.raises(ModelUnavailable):
            agent.ask("List football evidence")
    finally:
        agent.close()


def test_snapshot_final_answer_cannot_request_more_tools(tmp_path, monkeypatch):
    agent = Copilot(default_fixture(), tmp_path)
    question = "Describe pre-match form for synthetic:football:000590"
    monkeypatch.setattr(agent, "model_digest", lambda: None)
    answer = {"answer": "Fixture", "citation_ids": ["gold/match_history.parquet"], "abstained": False}
    message = {"content": json.dumps(answer), "tool_calls": []}

    def reply(url, **kwargs):
        assert "format" in kwargs["json"] and "tools" not in kwargs["json"]
        payload = {"done": True, "done_reason": "stop", "message": message}
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", reply)
    try:
        assert not agent.ask(question, mode="ollama")["abstained"]
        message["tool_calls"].append({"function": {"name": "get_prediction", "arguments": {}}})
        result = agent.ask(question, mode="ollama")
        assert result["abstained"] and not result["citations"]
    finally:
        agent.close()


@pytest.mark.parametrize("metadata", [
    {"done": False}, {"done": 1}, {"done": True, "done_reason": "length"}, {"error": "interrupted"},
])
def test_incomplete_generation_cannot_supply_a_cited_answer_or_tools(tmp_path, monkeypatch, metadata):
    from arena_copilot.agent import ModelUnavailable

    agent = Copilot(default_fixture(), tmp_path)
    monkeypatch.setattr(agent, "model_digest", lambda: None)
    answer = {"answer": "Fixture", "citation_ids": ["gold/match_history.parquet"], "abstained": False}
    message = {"content": json.dumps(answer)}

    def reply(url, **kwargs):
        return httpx.Response(200, json={**metadata, "message": message}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", reply)
    try:
        with pytest.raises(ModelUnavailable):
            agent.ask("Describe pre-match form for synthetic:football:000590", mode="ollama")
        message["tool_calls"] = [{"function": {"name": "list_matches", "arguments": {}}}]
        monkeypatch.setattr(agent.tools, "call", lambda *_: pytest.fail("partial call reached dispatch"))
        with pytest.raises(ModelUnavailable):
            agent.ask("List football evidence", mode="ollama")
    finally:
        agent.close()


@pytest.mark.parametrize("fields", [{"role": "user"}, {"role": "system"}, {"content": ["unexpected"]}])
def test_invalid_assistant_message_cannot_dispatch_tools(tmp_path, monkeypatch, fields):
    from arena_copilot.agent import ModelUnavailable

    call = {"function": {"name": "list_matches", "arguments": {}}}
    payload = {"message": {"role": "assistant", "content": "", "tool_calls": [call], **fields}}
    reply = httpx.Response(200, json=payload, request=httpx.Request("POST", "http://unused"))
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: reply)
    agent = Copilot(default_fixture(), tmp_path)
    monkeypatch.setattr(agent.tools, "call", lambda *_: pytest.fail("invalid message reached dispatch"))
    try:
        with pytest.raises(ModelUnavailable):
            agent.ask("List football evidence")
    finally:
        agent.close()


def test_response_model_must_match_the_recorded_model(tmp_path, monkeypatch):
    from arena_copilot.agent import ModelUnavailable

    agent = Copilot(default_fixture(), tmp_path)
    agent.model = "local"
    monkeypatch.setattr(agent, "model_digest", lambda: None)
    answer = {"answer": "Fixture", "citation_ids": ["gold/match_history.parquet"], "abstained": False}
    payload = {"model": "local:latest", "message": {"content": json.dumps(answer)}}

    def reply(url, **kwargs):
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", reply)
    question = "Describe pre-match form for synthetic:football:000590"
    try:
        assert agent.ask(question, mode="ollama")["model"] == "local"
        for name in ("local:other", "different", None):
            payload["model"] = name
            with pytest.raises(ModelUnavailable):
                agent.ask(question, mode="ollama")
        agent.model = "local:other"
        payload["model"] = "local"
        payload["message"] = {"tool_calls": [{"function": {"name": "list_matches", "arguments": {}}}]}
        monkeypatch.setattr(agent.tools, "call", lambda *_: pytest.fail("wrong model reached dispatch"))
        with pytest.raises(ModelUnavailable):
            agent.ask("List football evidence", mode="ollama")
    finally:
        agent.close()


def test_implicit_and_explicit_latest_tags_must_agree_on_digest(tmp_path, monkeypatch):
    models = [{"name": "local:latest", "digest": "one"}]
    monkeypatch.setattr(httpx, "get", lambda url, **kwargs: httpx.Response(
        200, json={"models": models}, request=httpx.Request("GET", url)))
    agent = Copilot(default_fixture(), tmp_path)
    agent.model = "local"
    try:
        assert agent.model_digest() == "one"
        models.append({"name": "local", "digest": "two"})
        assert agent.model_digest() is None
    finally:
        agent.close()


@pytest.mark.parametrize("name, field, value", [
    ("list_matches", "competition_name", ""),
    ("list_matches", "status", None),
    ("list_matches", "team_name", "  "),
    ("get_team_stats", "team_name", ""),
    ("get_team_stats", "sport", None),
])
def test_invalid_filters_cannot_turn_into_an_unfiltered_query(name, field, value):
    tools = Tools(default_fixture())
    with pytest.raises(ValueError):
        tools.call(name, {field: value})
    assert tools.call(name, {})["rows"]


@pytest.mark.parametrize("conflict", ["error", "model", "name"])
def test_failed_or_contradictory_tag_lookup_omits_digest(tmp_path, monkeypatch, conflict):
    tag = {"name": "local:latest", "model": "local", "digest": "fixture"}
    payload = {"models": [tag]}
    monkeypatch.setattr(httpx, "get", lambda url, **kwargs: httpx.Response(
        200, json=payload, request=httpx.Request("GET", url)))
    agent = Copilot(default_fixture(), tmp_path)
    agent.model = "local"
    try:
        assert agent.model_digest() == "fixture"
        if conflict == "error":
            payload["error"] = "incomplete listing"
        else:
            payload["models"].append({**tag, conflict: "another"})
        assert agent.model_digest() is None
    finally:
        agent.close()
