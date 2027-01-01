"""SQLite FTS5 BM25 + optional local embeddings, combined using RRF."""

import json
import lzma
import re
import sqlite3
import unicodedata
import zlib
from contextlib import closing
from itertools import islice, zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

import httpx
import numpy as np


class EmbeddingResponseError(ValueError):
    """The local embedding service returned an unusable payload."""


def matches_model(requested: str, reported: object) -> bool:
    def tagged(name: str) -> str:
        # Only the last path segment carries a tag. Preserve registry ports.
        return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"

    return isinstance(reported, str) and tagged(requested) == tagged(reported)


def embed(texts: list[str], base_url: str, model: str, query=False, timeout=120) -> np.ndarray:
    prefix = "search_query: " if query else "search_document: "
    response = httpx.post(base_url.rstrip("/") + "/api/embed", timeout=max(0.1, timeout),
                         json=dict(model=model, input=[prefix + t for t in texts], truncate=False, keep_alive=0))
    response.raise_for_status()
    try:
        payload = response.json(object_pairs_hook=unique_model_fields)
        # Query and document vectors must belong to the same model space.
        if (not isinstance(payload, dict) or payload.get("error") is not None
                or not matches_model(model, payload.get("model", model))):
            raise ValueError("Unexpected embedding response")
        rows = payload["embeddings"]
        # NumPy would silently turn JSON booleans and numeric strings into coordinates.
        if (not isinstance(rows, list) or len(rows) != len(texts)
                or any(not isinstance(row, list) or len(row) != 768
                       or any(type(x) not in (int, float) for x in row) for row in rows)):
            raise ValueError("Invalid embedding coordinates")
        vectors = np.asarray(rows, dtype=np.float32)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as error:
        raise EmbeddingResponseError("Expected finite 768-dimensional Nomic vectors") from error
    if vectors.shape != (len(texts), 768) or not np.all(np.isfinite(vectors)):
        raise EmbeddingResponseError("Expected finite 768-dimensional Nomic vectors")
    # Accumulate squared coordinates in float64 to cover the float32 range.
    directions = vectors.astype(np.float64)
    lengths = np.linalg.norm(directions, axis=1, keepdims=True)
    if np.any(lengths == 0):
        raise EmbeddingResponseError("Expected nonzero Nomic vectors")
    return (directions / lengths).astype(np.float32)


def unique_model_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("Duplicate field in model data")
        fields[key] = value
    return fields


class Retriever:
    def __init__(self, snapshot: Path, state: Path):
        self.snapshot, self.state = Path(snapshot), Path(state)
        self.state.mkdir(parents=True, exist_ok=True)
        self.documents = []
        for path in sorted((self.snapshot / "docs").glob("*.md")):
            body = path.read_text(encoding="utf-8")
            first_line = next((line for line in body.splitlines() if line.strip()), "").lstrip()
            title = first_line.lstrip("#").strip() or path.stem
            self.documents.append(dict(id=f"docs/{path.name}", title=title, text=body))
        self.database = self.state / "retrieval.db"
        # The table suffix is a hexadecimal digest of the evidence corpus.
        self._table = f"documents_{self.fingerprint()}"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS {self._table} USING fts5(id UNINDEXED,title,text)")
            rows = [(doc["id"], unicodedata.normalize("NFC", doc["title"]),
                     unicodedata.normalize("NFC", doc["text"])) for doc in self.documents]
            # Reuse an unchanged corpus without rewriting the FTS index.
            # A matching table name alone cannot detect missing or stale rows.
            # Invalid UTF-8 in cached TEXT must compare unequal to strict UTF-8
            # source documents so the cache can be repaired on this connection.
            db.text_factory = lambda raw: raw.decode("utf-8", errors="surrogateescape")
            with closing(db.execute(f"SELECT id, title, text FROM {self._table} ORDER BY rowid")) as stored:
                unchanged = all(actual == expected for actual, expected in zip_longest(stored, rows))
            if not unchanged:
                db.execute(f"DELETE FROM {self._table}")
                db.executemany(f"INSERT INTO {self._table} VALUES (?,?,?)", rows)

    def build_vectors(self, base_url: str, model: str):
        vectors = embed([d["text"] for d in self.documents], base_url, model)
        metadata = dict(ids=[d["id"] for d in self.documents], model=model, fingerprint=self.fingerprint())
        destination = self.state / "vectors.npz"
        with TemporaryDirectory(dir=self.state, prefix=".vector-index-") as directory:
            staged = Path(directory) / destination.name
            np.savez(staged, metadata=np.array(json.dumps(metadata)), vectors=vectors)
            staged.replace(destination)

    def load_vectors(self, model: str) -> np.ndarray:
        bundle, meta_path = self.state / "vectors.npz", self.state / "vectors.json"
        if not bundle.exists() and not meta_path.exists():
            raise ValueError("Build embeddings with arena-copilot index before hybrid retrieval")
        message = "Rebuild the local embedding index with arena-copilot index"
        try:
            if bundle.exists():
                with np.load(bundle, allow_pickle=False) as archive:
                    # ZIP permits duplicate names. Require an unambiguous
                    # matrix and metadata pair before loading either array.
                    if archive.files.count("metadata") != 1 or archive.files.count("vectors") != 1:
                        raise ValueError(message)
                    try:
                        metadata = archive["metadata"]
                        if not isinstance(metadata, np.ndarray) or metadata.shape != ():
                            raise ValueError(message)
                        meta = json.loads(metadata.item(), object_pairs_hook=unique_model_fields)
                        vectors = archive["vectors"]
                    except RuntimeError as error:
                        # ZIP uses RuntimeError for encrypted members and its
                        # subclass NotImplementedError for unsupported codecs.
                        raise ValueError(message) from error
            else:
                meta = json.loads(meta_path.read_text(encoding="utf-8"), object_pairs_hook=unique_model_fields)
                with (self.state / "vectors.npy").open("rb") as matrix:
                    vectors = np.load(matrix, allow_pickle=False)
        except (OSError, EOFError, ValueError, TypeError, KeyError, BadZipFile, zlib.error, lzma.LZMAError, RecursionError) as error:
            raise ValueError(message) from error
        ids = [document["id"] for document in self.documents]
        if (not isinstance(meta, dict) or meta.get("ids") != ids
                or meta.get("fingerprint") != self.fingerprint() or meta.get("model") != model
                or not isinstance(vectors, np.ndarray) or vectors.shape != (len(ids), 768)
                or vectors.dtype != np.float32 or not np.isfinite(vectors).all()):
            raise ValueError(message)
        # Dot products represent cosine similarity only for unit document vectors.
        squared_lengths = np.einsum("ij,ij->i", vectors, vectors, dtype=np.float64)
        if not np.allclose(squared_lengths, 1, rtol=1e-5, atol=0):
            raise ValueError(message)
        return vectors

    def fingerprint(self):
        import hashlib
        return hashlib.sha256(json.dumps(self.documents, sort_keys=True).encode()).hexdigest()

    def search(self, question: str, limit=3, base_url=None, model=None, timeout=120):
        matches = re.finditer(r"[^\W_]+", unicodedata.normalize("NFC", question))
        words = [match.group() for match in islice(matches, 40)]
        if not words:
            return []
        expression = " OR ".join('"' + w + '"' for w in words)
        with closing(sqlite3.connect(self.database)) as db:
            lexical = db.execute(
                f"SELECT id FROM {self._table} WHERE {self._table} MATCH ? ORDER BY bm25({self._table}), id LIMIT 20",
                (expression,),
            ).fetchall()
        rankings = [[r[0] for r in lexical]]
        if base_url and model:
            ids = [document["id"] for document in self.documents]
            vectors = self.load_vectors(model)
            query = embed([question], base_url, model, query=True, timeout=timeout)[0]
            # The index follows document ID order. Keep it for ties before taking the top 20.
            rankings.append([ids[i] for i in np.argsort(-(vectors @ query), kind="stable")[:20]])
        scores = {}
        for ranking in rankings:
            for rank, ident in enumerate(ranking, 1):
                scores[ident] = scores.get(ident, 0) + 1 / (60 + rank)
        order = sorted(scores, key=lambda k: (-scores[k], k))[:limit]
        by_id = {d["id"]: d for d in self.documents}
        return [dict(by_id[k], score=scores[k]) for k in order]
