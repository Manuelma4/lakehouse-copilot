"""SQLite FTS5 BM25 + optional local embeddings, combined using RRF."""

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
import numpy as np


def embed(texts: list[str], base_url: str, model: str, query=False, timeout=120) -> np.ndarray:
    prefix = "search_query: " if query else "search_document: "
    response = httpx.post(base_url.rstrip("/") + "/api/embed", timeout=max(0.1, timeout),
                         json=dict(model=model, input=[prefix + t for t in texts], truncate=False, keep_alive=0))
    response.raise_for_status()
    vectors = np.asarray(response.json()["embeddings"], dtype=np.float32)
    if vectors.shape != (len(texts), 768) or not np.all(np.isfinite(vectors)):
        raise ValueError("Expected finite 768-dimensional Nomic vectors")
    return vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)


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
            db.execute(f"DELETE FROM {self._table}")
            db.executemany(f"INSERT INTO {self._table} VALUES (?,?,?)",
                           [(d["id"], d["title"], d["text"]) for d in self.documents])

    def build_vectors(self, base_url: str, model: str):
        vectors = embed([d["text"] for d in self.documents], base_url, model)
        np.save(self.state / "vectors.npy", vectors, allow_pickle=False)
        (self.state / "vectors.json").write_text(json.dumps(dict(
            ids=[d["id"] for d in self.documents], model=model,
            fingerprint=self.fingerprint())), encoding="utf-8")

    def fingerprint(self):
        import hashlib
        return hashlib.sha256(json.dumps(self.documents, sort_keys=True).encode()).hexdigest()

    def search(self, question: str, limit=3, base_url=None, model=None, timeout=120):
        words = re.findall(r"[A-Za-z0-9]+", question)[:40]
        if not words:
            return []
        expression = " OR ".join('"' + w + '"' for w in words)
        with closing(sqlite3.connect(self.database)) as db:
            lexical = db.execute(
                f"SELECT id FROM {self._table} WHERE {self._table} MATCH ? ORDER BY bm25({self._table}) LIMIT 20",
                (expression,),
            ).fetchall()
        rankings = [[r[0] for r in lexical]]
        if base_url and model:
            meta_path = self.state / "vectors.json"
            if not meta_path.exists():
                raise ValueError("Build embeddings with arena-copilot index before hybrid retrieval")
            ids = [document["id"] for document in self.documents]
            message = "Rebuild the local embedding index with arena-copilot index"
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                with (self.state / "vectors.npy").open("rb") as matrix:
                    vectors = np.load(matrix, allow_pickle=False)
            except (OSError, EOFError, ValueError) as error:
                raise ValueError(message) from error
            if (not isinstance(meta, dict) or meta.get("ids") != ids
                    or meta.get("fingerprint") != self.fingerprint() or meta.get("model") != model
                    or not isinstance(vectors, np.ndarray) or vectors.shape != (len(ids), 768)
                    or vectors.dtype != np.float32 or not np.isfinite(vectors).all()):
                raise ValueError(message)
            query = embed([question], base_url, model, query=True, timeout=timeout)[0]
            rankings.append([ids[i] for i in np.argsort(-(vectors @ query))[:20]])
        scores = {}
        for ranking in rankings:
            for rank, ident in enumerate(ranking, 1):
                scores[ident] = scores.get(ident, 0) + 1 / (60 + rank)
        order = sorted(scores, key=lambda k: (-scores[k], k))[:limit]
        by_id = {d["id"]: d for d in self.documents}
        return [dict(by_id[k], score=scores[k]) for k in order]
