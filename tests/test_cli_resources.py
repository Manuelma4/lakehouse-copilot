import sqlite3

import pytest

from arena_copilot import cli


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["ask", " ", "--mode", "evidence"], "character question"),
        (["index"], "embedding service unavailable"),
    ],
)
def test_failed_command_closes_the_checkpoint_connection(tmp_path, monkeypatch, arguments, message):
    original = cli.Copilot
    agents = []

    def unavailable(*_args):
        raise ValueError("embedding service unavailable")

    def capture_agent(snapshot, state):
        agent = original(snapshot, state)
        agents.append(agent)
        monkeypatch.setattr(agent.retriever, "build_vectors", unavailable)
        return agent

    monkeypatch.setattr(cli, "Copilot", capture_agent)
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "")
    try:
        with pytest.raises(ValueError, match=message):
            cli.main(["--snapshot", str(cli.default_fixture()), "--state", str(tmp_path), *arguments])
        assert len(agents) == 1
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            agents[0].checkpoint_connection.execute("SELECT 1")
    finally:
        for agent in agents:
            agent.close()
