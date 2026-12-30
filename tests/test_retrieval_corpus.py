import sqlite3
from contextlib import closing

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


def test_lexical_retrieval_accepts_unicode_terms_punctuation_and_decomposed_accents(tmp_path):
    root = write_corpus(tmp_path / "source", "notes.md", "# Notes\nCafé rankings and 東京 teams.\n")
    index = Retriever(root, tmp_path / "state")
    for question in ("Café?", "Cafe\u0301", "東京", "cafe"):
        assert index.search(question)[0]["id"] == "docs/notes.md"
    assert index.search("!!!") == []


def test_lexical_index_normalizes_evidence_without_changing_source_text(tmp_path):
    body = '# Notes\nThe Japanese term is カ\u3099ラス.\n'
    root = write_corpus(tmp_path / 'source', 'notes.md', body)
    retriever = Retriever(root, tmp_path / 'state')
    assert retriever.search('ガラス')[0]['text'] == body


def test_equal_lexical_scores_use_document_order_at_candidate_limit(tmp_path):
    root = write_corpus(tmp_path / "source", "00.md", "# Evidence\nSynthetic fixture.\n")
    for number in range(1, 21):
        (root / "docs" / f"{number:02}.md").write_text("# Evidence\nSynthetic fixture.\n", encoding="utf-8")
    retriever = Retriever(root, tmp_path / "state")
    with closing(sqlite3.connect(retriever.database)) as db, db:
        db.execute(f"DELETE FROM {retriever._table}")
        db.executemany(f"INSERT INTO {retriever._table} VALUES (?,?,?)",
                       [(doc["id"], doc["title"], doc["text"]) for doc in reversed(retriever.documents)])
    assert [row["id"] for row in retriever.search("synthetic", limit=20)] == [
        f"docs/{number:02}.md" for number in range(20)
    ]


def test_reopening_unchanged_lexical_evidence_avoids_writes_and_repairs_stale_rows(tmp_path):
    root = write_corpus(tmp_path / "source", "notes.md", "# Cafe\u0301\nSynthetic stadium notes.")
    state = tmp_path / "state"
    first = Retriever(root, state)
    expected = first.search("stadium")
    assert expected
    with closing(sqlite3.connect(first.database)) as observer:
        before = observer.execute("PRAGMA data_version").fetchone()
        assert Retriever(root, state).search("stadium") == expected
        assert observer.execute("PRAGMA data_version").fetchone() == before
        with observer:
            observer.execute(f"UPDATE {first._table} SET text = 'stale'")
    repaired = Retriever(root, state)
    assert repaired.search("stadium") == expected
    assert repaired.search("stale") == []


def test_reopening_repairs_missing_extra_and_undecodable_fts_rows(tmp_path):
    root = write_corpus(tmp_path / "source", "notes.md", "# Notes\nSynthetic stadium.")
    state = tmp_path / "state"
    first = Retriever(root, state)
    expected = first.search("stadium")
    for statement in (
        f"DELETE FROM {first._table}",
        f"INSERT INTO {first._table} VALUES ('extra', 'extra', 'extra')",
        f"UPDATE {first._table} SET text = CAST(x'80' AS TEXT)",
    ):
        with closing(sqlite3.connect(first.database)) as db, db:
            db.execute(statement)
        repaired = Retriever(root, state)
        assert repaired.search("stadium") == expected
        with closing(sqlite3.connect(first.database)) as db:
            assert db.execute(f"SELECT count(*) FROM {first._table}").fetchone() == (1,)


def test_reopening_identical_corpus_with_an_active_reader(tmp_path):
    root = write_corpus(tmp_path / "source", "notes.md", "# Notes\nSynthetic stadium.")
    first = Retriever(root, tmp_path / "state")
    with closing(sqlite3.connect(first.database)) as reader:
        reader.execute("BEGIN")
        assert reader.execute(f"SELECT count(*) FROM {first._table}").fetchone() == (1,)
        reopened = Retriever(root, first.state)
        assert reopened.search("stadium") == first.search("stadium")
        assert reopened.search("absent") == []


def test_lexical_limit_counts_repeated_words_and_keeps_the_fortieth(tmp_path):
    root = write_corpus(tmp_path / "source", "notes.md", "# Café")
    (root / "docs" / "later.md").write_text("# Travel", encoding="utf-8")
    index = Retriever(root, tmp_path / "state")
    prefix = "missing_" * 39 + "Cafe\u0301"
    hits = index.search(prefix)
    assert [row["id"] for row in hits] == ["docs/notes.md"]
    assert index.search(prefix + " travel" * 1000) == hits
