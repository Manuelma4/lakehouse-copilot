import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from arena_copilot import agent
from arena_copilot.research_agent import ResearchCopilot
from arena_copilot.snapshot import default_fixture


@pytest.mark.parametrize("kind", ["synthetic", "research"])
def test_failed_graph_compile_closes_the_checkpoint_connection(tmp_path, monkeypatch, kind):
    opened = []
    connect = sqlite3.connect

    def track(path, *args, **kwargs):
        db = connect(path, *args, **kwargs)
        if Path(path).name == "checkpoints.db":
            opened.append(db)
        return db

    def fail(_graph, **_kwargs):
        raise RuntimeError("graph did not compile")

    monkeypatch.setattr(sqlite3, "connect", track)
    monkeypatch.setattr(agent.StateGraph, "compile", fail)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "")
    try:
        with pytest.raises(RuntimeError, match="graph did not compile"):
            if kind == "synthetic":
                agent.Copilot(default_fixture(), tmp_path)
            else:
                ResearchCopilot(SimpleNamespace(fingerprint="a" * 64), SimpleNamespace(observability=None), tmp_path)
        assert len(opened) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            opened[0].execute("SELECT 1")
    finally:
        for db in opened:
            db.close()
