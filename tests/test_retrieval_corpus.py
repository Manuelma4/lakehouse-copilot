from arena_copilot.retrieval import Retriever


def write_corpus(root, name, body):
    docs = root / "docs"
    docs.mkdir(parents=True)
    (docs / name).write_text(body, encoding="utf-8")
    return root


def test_retrievers_sharing_state_keep_lexical_evidence_from_their_own_corpus(tmp_path):
    state = tmp_path / "state"
    football = write_corpus(tmp_path / "football", "season.md", "# Football fixtures\nSynthetic stadium notes.\n")
    valorant = write_corpus(tmp_path / "valorant", "maps.md", "# VALORANT map list\nSynthetic arena notes.\n")
    old_reader = Retriever(football, state)
    assert old_reader.search("stadium")[0]["id"] == "docs/season.md"

    new_reader = Retriever(valorant, state)

    assert new_reader.search("arena")[0]["id"] == "docs/maps.md"
    assert old_reader.search("stadium")[0]["id"] == "docs/season.md"
    assert old_reader.search("arena") == []
    assert new_reader.search("stadium") == []
    assert Retriever(football, state).search("stadium") == old_reader.search("stadium")
