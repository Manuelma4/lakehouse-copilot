import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path


def test_retrieval_evaluation_does_not_change_runtime_state(tmp_path):
    project = Path(__file__).resolve().parents[1]
    fixtures = tmp_path / "evaluation"
    fixtures.mkdir()
    shutil.copyfile(project / "evaluation/cases.py", fixtures / "cases.py")
    state = tmp_path / "data/copilot"
    state.mkdir(parents=True)
    database = state / "retrieval.db"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE known_state (name)")
        db.execute("INSERT INTO known_state VALUES ('existing runtime')")
    original = database.read_bytes()
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    output = tmp_path / "report.json"

    result = subprocess.run(
        [sys.executable, str(project / "scripts/evaluate_retrieval.py"), "--output", str(output)],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(project / "src"), "TMPDIR": str(temporary)},
        capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["embedding_model"] is None
    assert report["metrics"]["holdout"]["lexical"] >= 0
    assert list(state.iterdir()) == [database]
    assert database.read_bytes() == original
    assert list(temporary.iterdir()) == []
