import json

import numpy as np
import pytest

from arena_copilot.retrieval import Retriever


def sample_vector_index(tmp_path, monkeypatch):
    docs = tmp_path / "snapshot" / "docs"
    docs.mkdir(parents=True)
    (docs / "notes.md").write_text("# Team notes\nSynthetic evidence.\n", encoding="utf-8")
    index = Retriever(docs.parent, tmp_path / "state")
    calls = []

    def embed(texts, *args, query=False, **kwargs):
        calls.append(query)
        return np.full((len(texts), 768), 1 / np.sqrt(768), dtype=np.float32)

    monkeypatch.setattr("arena_copilot.retrieval.embed", embed)
    index.build_vectors("offline", "example-model")
    return index, calls


@pytest.mark.parametrize("damage", ["wrong document", "wrong shape", "nonfinite", "missing matrix", "invalid metadata"])
def test_hybrid_search_rejects_damaged_index_before_query_embedding(tmp_path, monkeypatch, damage):
    index, calls = sample_vector_index(tmp_path, monkeypatch)
    meta_path = index.state / "vectors.json"
    values_path = index.state / "vectors.npy"
    if damage == "wrong document":
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
        metadata["ids"] = ["docs/another.md"]
        meta_path.write_text(json.dumps(metadata), encoding="utf-8")
    elif damage == "wrong shape":
        np.save(values_path, np.zeros((1, 4), dtype=np.float32), allow_pickle=False)
    elif damage == "nonfinite":
        np.save(values_path, np.full((1, 768), np.nan, dtype=np.float32), allow_pickle=False)
    elif damage == "missing matrix":
        values_path.unlink()
    else:
        meta_path.write_text("[]", encoding="utf-8")

    with pytest.raises(ValueError, match="Rebuild the local embedding index"):
        index.search("synthetic", base_url="offline", model="example-model")

    assert calls == [False]
    assert index.search("synthetic")[0]["id"] == "docs/notes.md"


def test_hybrid_search_keeps_valid_saved_indexes(tmp_path, monkeypatch):
    index, calls = sample_vector_index(tmp_path, monkeypatch)

    rows = index.search("synthetic", base_url="offline", model="example-model")

    assert [row["id"] for row in rows] == ["docs/notes.md"]
    assert calls == [False, True]
