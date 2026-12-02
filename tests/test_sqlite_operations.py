import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from arena_copilot.agent import Copilot
from arena_copilot.observability import Observability
from arena_copilot.openfootball import OpenFootballResearch, default_research
from arena_copilot.research_agent import ResearchCopilot
from arena_copilot.snapshot import default_fixture


@pytest.mark.parametrize("kind", ["synthetic", "research"])
def test_trace_feedback_and_retrieval_handles_close_after_use(tmp_path, monkeypatch, kind):
    opened = []
    connect = sqlite3.connect

    def track(path, *args, **kwargs):
        db = connect(path, *args, **kwargs)
        if Path(path).name in {"traces.db", "retrieval.db"}:
            opened.append(db)
        return db

    monkeypatch.setattr(sqlite3, "connect", track)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "")
    if kind == "synthetic":
        agent = Copilot(default_fixture(), tmp_path)
        assert agent.retriever.search("results", limit=2)
        question, context = "How many football matches are finished?", {}
    else:
        research = OpenFootballResearch(default_research())
        agent = ResearchCopilot(research, SimpleNamespace(observability=Observability(), request_timeout=30), tmp_path)
        question = "Inspect this source match"
        context = {"match_id": research.payload["matches"][0]["match_id"]}
    try:
        answer = agent.ask(question, mode="evidence", **context)
        agent.feedback(answer["trace_id"], 1, "Verified")
        with pytest.raises(ValueError, match="Unknown .*trace ID"):
            agent.feedback("0" * 32, 1)
        assert len(opened) >= 4
        fresh = connect(agent.trace_db)
        try:
            assert fresh.execute("SELECT trace_id FROM traces").fetchall() == [(answer["trace_id"],)]
            assert fresh.execute("SELECT rating,comment FROM feedback").fetchall() == [(1, "Verified")]
        finally:
            fresh.close()
        for db in opened:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                db.execute("SELECT 1")
    finally:
        agent.close()
        for db in opened:
            db.close()
