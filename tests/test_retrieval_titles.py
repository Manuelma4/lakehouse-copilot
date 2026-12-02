import pytest

from arena_copilot.retrieval import Retriever


@pytest.mark.parametrize(("body", "title"), [
    ("\n \n## Café rankings\nSynthetic notes.\n", "Café rankings"),
    ("\n  Rankings summary  \nSynthetic notes.\n", "Rankings summary"),
    ("# \n\nSynthetic notes.\n", "league-notes"),
])
def test_retrieval_uses_readable_evidence_titles(tmp_path, body, title):
    snapshot = tmp_path / "snapshot"
    docs = snapshot / "docs"
    docs.mkdir(parents=True)
    (docs / "league-notes.md").write_text(body, encoding="utf-8")

    evidence = Retriever(snapshot, tmp_path / "state").search("Synthetic")

    assert len(evidence) == 1
    assert evidence[0]["id"] == "docs/league-notes.md"
    assert evidence[0]["title"] == title
    assert evidence[0]["text"] == body
