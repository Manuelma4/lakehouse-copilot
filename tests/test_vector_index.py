import json
from pathlib import Path

import numpy as np
import pytest

from arena_copilot.retrieval import Retriever


def sample_vector_index(tmp_path, monkeypatch, *, legacy=False):
    docs = tmp_path / "snapshot" / "docs"
    docs.mkdir(parents=True)
    (docs / "notes.md").write_text("# Team notes\nSynthetic evidence.\n", encoding="utf-8")
    index = Retriever(docs.parent, tmp_path / "state")
    calls = []

    def embed(texts, *args, query=False, **kwargs):
        calls.append(query)
        return np.full((len(texts), 768), 1 / np.sqrt(768), dtype=np.float32)

    monkeypatch.setattr("arena_copilot.retrieval.embed", embed)
    if legacy:
        vectors = embed(["Synthetic evidence"])
        np.save(index.state / "vectors.npy", vectors, allow_pickle=False)
        metadata = dict(ids=["docs/notes.md"], fingerprint=index.fingerprint(), model="example-model")
        (index.state / "vectors.json").write_text(json.dumps(metadata), encoding="utf-8")
    else:
        index.build_vectors("offline", "example-model")
    return index, calls


@pytest.mark.parametrize("damage", ["wrong document", "wrong shape", "nonfinite", "missing matrix", "invalid metadata"])
def test_hybrid_search_rejects_damaged_index_before_query_embedding(tmp_path, monkeypatch, damage):
    index, calls = sample_vector_index(tmp_path, monkeypatch, legacy=True)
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


@pytest.mark.parametrize("legacy", [False, True])
def test_hybrid_search_keeps_valid_saved_indexes(tmp_path, monkeypatch, legacy):
    index, calls = sample_vector_index(tmp_path, monkeypatch, legacy=legacy)

    rows = index.search("synthetic", base_url="offline", model="example-model")

    assert [row["id"] for row in rows] == ["docs/notes.md"]
    assert calls == [False, True]



def test_failed_embedding_rebuild_keeps_previous_index(tmp_path, monkeypatch):
    index, calls = sample_vector_index(tmp_path, monkeypatch)
    previous = {path.name: path.read_bytes() for path in index.state.glob("vectors*")}

    def fail_archive(path, *args, **entries):
        Path(path).write_bytes(b"partial artifact")
        raise OSError("the index could not be written")

    with monkeypatch.context() as patch:
        patch.setattr(np, "save", fail_archive)
        patch.setattr(np, "savez", fail_archive)
        with pytest.raises(OSError, match="could not be written"):
            index.build_vectors("offline", "second-model")

    assert {path.name: path.read_bytes() for path in index.state.glob("vectors*")} == previous
    assert index.search("synthetic", base_url="offline", model="example-model")[0]["id"] == "docs/notes.md"
    assert not list(index.state.glob(".vector-index-*"))


def test_corrupt_embedding_bundle_is_rejected_before_query_embed(tmp_path, monkeypatch):
    index, calls = sample_vector_index(tmp_path, monkeypatch)
    (index.state / "vectors.npz").write_bytes(b"invalid index archive")

    with pytest.raises(ValueError, match="Rebuild the local embedding index"):
        index.search("synthetic", base_url="offline", model="example-model")

    assert calls == [False]


@pytest.mark.parametrize("legacy", [False, True])
def test_unreadable_metadata_never_queries_the_embedding_service(tmp_path, monkeypatch, legacy):
    index, calls = sample_vector_index(tmp_path, monkeypatch, legacy=legacy)

    def decode(_content, **_kwargs):
        raise RecursionError("metadata parser depth limit")

    monkeypatch.setattr("arena_copilot.retrieval.json.loads", decode)
    with pytest.raises(ValueError, match="Rebuild the local embedding index"):
        index.search("synthetic", base_url="offline", model="example-model")

    assert calls == [False]
    assert index.search("synthetic")[0]["id"] == "docs/notes.md"


@pytest.mark.parametrize('legacy', [False, True])
def test_zero_saved_vector_fails_before_embedding_the_query(tmp_path, monkeypatch, legacy):
    index, calls = sample_vector_index(tmp_path, monkeypatch, legacy=legacy)
    empty = np.zeros((1, 768), dtype=np.float32)
    if legacy:
        np.save(index.state / 'vectors.npy', empty, allow_pickle=False)
    else:
        bundle = index.state / 'vectors.npz'
        with np.load(bundle, allow_pickle=False) as archive:
            metadata = archive['metadata']
        np.savez(bundle, metadata=metadata, vectors=empty)

    with pytest.raises(ValueError, match='Rebuild the local embedding index'):
        index.search('synthetic', base_url='offline', model='example-model')
    assert calls == [False]
    assert index.search('synthetic')[0]['id'] == 'docs/notes.md'


def test_equal_vector_scores_use_document_order_at_candidate_limit(tmp_path, monkeypatch):
    docs = tmp_path / "snapshot" / "docs"
    docs.mkdir(parents=True)
    for position in range(40):
        (docs / f"{position:02}.md").write_text("# Evidence\nSynthetic fixture.\n", encoding="utf-8")
    index = Retriever(docs.parent, tmp_path / "state")
    vectors = np.zeros((40, 768), dtype=np.float32)
    vectors[::2, 0] = 1
    vectors[1::2, 1] = 1
    vectors[-1] = vectors[0]

    def embed(texts, *args, query=False, **kwargs):
        return vectors[:1] if query else vectors

    monkeypatch.setattr("arena_copilot.retrieval.embed", embed)
    index.build_vectors("offline", "example-model")

    rows = index.search("unmatched", limit=20, base_url="offline", model="example-model")

    assert [row["id"] for row in rows] == [f"docs/{position:02}.md" for position in range(0, 40, 2)]


@pytest.mark.parametrize("legacy", [False, True])
def test_saved_index_refuses_conflicting_model_metadata(tmp_path, monkeypatch, legacy):
    index, calls = sample_vector_index(tmp_path, monkeypatch, legacy=legacy)
    if legacy:
        path = index.state / "vectors.json"
        metadata = path.read_text(encoding="utf-8")
    else:
        path = index.state / "vectors.npz"
        with np.load(path, allow_pickle=False) as archive:
            metadata = archive["metadata"].item()
            vectors = archive["vectors"]
    ambiguous = '{"model":"another-model",' + metadata[1:]
    if legacy:
        path.write_text(ambiguous, encoding="utf-8")
    else:
        np.savez(path, metadata=np.array(ambiguous), vectors=vectors)

    with pytest.raises(ValueError, match="Rebuild the local embedding index"):
        index.search("synthetic", base_url="offline", model="example-model")

    assert calls == [False]
    assert index.search("synthetic")[0]["id"] == "docs/notes.md"


@pytest.mark.parametrize("legacy", [False, True])
def test_unscaled_saved_vectors_fail_before_query_embedding(tmp_path, monkeypatch, legacy):
    index, calls = sample_vector_index(tmp_path, monkeypatch, legacy=legacy)
    if legacy:
        path = index.state / "vectors.npy"
        np.save(path, np.load(path, allow_pickle=False) * 2, allow_pickle=False)
    else:
        path = index.state / "vectors.npz"
        with np.load(path, allow_pickle=False) as archive:
            metadata, vectors = archive["metadata"], archive["vectors"]
        np.savez(path, metadata=metadata, vectors=vectors * 2)

    with pytest.raises(ValueError, match="Rebuild the local embedding index"):
        index.search("synthetic", base_url="offline", model="example-model")
    assert calls == [False]
    assert index.search("synthetic")[0]["id"] == "docs/notes.md"


@pytest.mark.parametrize("member", ["metadata.npy", "vectors.npy"])
def test_duplicate_bundle_entries_fail_before_query_embedding(tmp_path, monkeypatch, member):
    from zipfile import ZipFile

    index, calls = sample_vector_index(tmp_path, monkeypatch)
    with ZipFile(index.state / "vectors.npz", "a") as archive:
        original = archive.read(member)
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr(member, original)

    with pytest.raises(ValueError, match="Rebuild the local embedding index"):
        index.search("synthetic", base_url="offline", model="example-model")
    assert calls == [False]
    assert index.search("synthetic")[0]["id"] == "docs/notes.md"


def test_wrong_model_rebuild_preserves_the_last_usable_bundle(tmp_path, monkeypatch):
    import httpx

    from arena_copilot.retrieval import EmbeddingResponseError, embed

    index, _ = sample_vector_index(tmp_path, monkeypatch)
    bundle = index.state / "vectors.npz"
    previous = bundle.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr("arena_copilot.retrieval.embed", embed)
        patch.setattr(httpx, "post", lambda url, **kwargs: httpx.Response(
            200, json={"model": "other", "embeddings": [[1] * 768]}, request=httpx.Request("POST", url)))
        with pytest.raises(EmbeddingResponseError):
            index.build_vectors("http://unused", "example-model")
    assert bundle.read_bytes() == previous
    assert index.search("synthetic", base_url="offline", model="example-model")[0]["id"] == "docs/notes.md"


@pytest.mark.parametrize("raw", [False, True])
def test_bundle_requires_scalar_array_metadata_before_query_embedding(tmp_path, monkeypatch, raw):
    from zipfile import ZipFile

    index, calls = sample_vector_index(tmp_path, monkeypatch)
    bundle = index.state / "vectors.npz"
    if raw:
        with ZipFile(bundle) as archive:
            matrix = archive.read("vectors.npy")
        with ZipFile(bundle, "w") as archive:
            archive.writestr("vectors.npy", matrix)
            archive.writestr("metadata.npy", b"{}")
    else:
        with np.load(bundle, allow_pickle=False) as archive:
            metadata, vectors = archive["metadata"], archive["vectors"]
        np.savez(bundle, metadata=metadata.reshape(1), vectors=vectors)

    with pytest.raises(ValueError, match="Rebuild the local embedding index"):
        index.search("synthetic", base_url="offline", model="example-model")
    assert calls == [False]
    assert index.search("synthetic")[0]["id"] == "docs/notes.md"


@pytest.mark.parametrize("codec", ["deflate", "lzma"])
def test_corrupt_stream_reports_rebuild_before_query_embedding(tmp_path, monkeypatch, codec):
    from zipfile import ZIP_DEFLATED, ZIP_LZMA, ZipFile

    compression = ZIP_DEFLATED if codec == "deflate" else ZIP_LZMA

    index, calls = sample_vector_index(tmp_path, monkeypatch)
    bundle = index.state / "vectors.npz"
    with ZipFile(bundle) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    with ZipFile(bundle, "w", compression=compression) as archive:
        for name, body in members.items():
            archive.writestr(name, body)
    assert index.load_vectors("example-model").shape == (1, 768)
    with ZipFile(bundle) as archive:
        member = archive.getinfo("vectors.npy")
    offset = member.header_offset + 30 + len(member.filename) + len(member.extra)
    damaged = bytearray(bundle.read_bytes())
    if codec == "deflate":
        damaged[offset] |= 0b110  # Reserved DEFLATE block type.
    else:
        damaged[offset + 4] = 0xff  # Invalid LZMA properties after the ZIP codec header.
    bundle.write_bytes(damaged)
    with pytest.raises(ValueError, match="Rebuild the local embedding index"):
        index.search("synthetic", base_url="offline", model="example-model")
    assert calls == [False]
    assert index.search("synthetic")[0]["id"] == "docs/notes.md"


@pytest.mark.parametrize("damage", ["unknown_method", "encrypted"])
def test_unreadable_bundle_member_requests_rebuild_before_query_embedding(tmp_path, monkeypatch, damage):
    from zipfile import ZipFile

    index, calls = sample_vector_index(tmp_path, monkeypatch)
    bundle = index.state / "vectors.npz"
    with ZipFile(bundle) as archive:
        first = archive.infolist()[0]
    # Update both ZIP headers while keeping the directory readable.
    damaged = bytearray(bundle.read_bytes())
    central = damaged.index(b"PK\x01\x02")
    for flags in (first.header_offset + 6, central + 8):
        if damage == "encrypted":
            damaged[flags] |= 1
        else:
            damaged[flags + 2:flags + 4] = b"\xff\xff"
    bundle.write_bytes(damaged)
    with pytest.raises(ValueError, match="Rebuild the local embedding index"):
        index.search("synthetic", base_url="offline", model="example-model")
    assert calls == [False]
    assert index.search("synthetic")[0]["id"] == "docs/notes.md"
