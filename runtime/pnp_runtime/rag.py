"""Local, application-scoped Markdown retrieval index."""

from __future__ import annotations

import argparse
from collections import OrderedDict
from contextlib import closing
import json
import math
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from urllib.parse import quote, urlparse
from uuid import uuid4

import faiss
import httpx
import numpy as np


@dataclass(frozen=True)
class Passage:
    text: str
    source: str
    embedding: tuple[float, ...] = ()


SINGLE_APP_RAG_ID = "local"
_INDEX_CACHE: OrderedDict[tuple[Path, str, str], faiss.Index] = OrderedDict()
_CACHE_LOCK = Lock()
_CACHE_LIMIT = 8


def _normalized(vectors: list[tuple[float, ...]]) -> np.ndarray:
    _validate_vectors(vectors)
    array = np.asarray(vectors, dtype=np.float64)
    lengths = np.linalg.norm(array, axis=1, keepdims=True)
    if not np.all(np.isfinite(lengths) & (lengths > 0)):
        raise ValueError("embedding vectors must have finite, nonzero norms")
    return np.ascontiguousarray(array / lengths, dtype=np.float32)


def _hnsw(vectors: list[tuple[float, ...]]) -> faiss.Index:
    array = _normalized(vectors)
    index = faiss.IndexHNSWFlat(array.shape[1], 32, faiss.METRIC_INNER_PRODUCT)
    index.hnsw.efConstruction = 80
    index.hnsw.efSearch = 64
    index.add(array)
    return index


def _valid_source_base_url(value: str) -> bool:
    parsed = urlparse(value)
    if value.startswith("/"):
        return (not value.startswith("//") and not parsed.netloc and not parsed.query and not parsed.fragment
                and "\\" not in value and not any(char.isspace() for char in value))
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc) and not parsed.query and not parsed.fragment


def _chunks(path: Path, content: str, source_base_url: str | None) -> list[Passage]:
    """Split Markdown by heading and paragraph; absent a base, link from site root."""
    rel_path = quote(path.as_posix(), safe="/-._~")
    rel = "/" + rel_path.lstrip("/")
    if source_base_url:
        if not _valid_source_base_url(source_base_url):
            raise ValueError("source_base_url must be an http(s) URL or safe root-relative path")
        rel = source_base_url.rstrip("/") + "/" + rel_path.lstrip("/")
    heading = None
    sections: list[tuple[str, str]] = []
    buf: list[str] = []
    for line in content.splitlines():
        m = re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", line)
        if m:
            if buf or heading:
                sections.append((heading or "Документ", "\n".join(buf).strip()))
                buf = []
            heading = m.group(1).strip()[:300]
        elif line.strip():
            buf.append(line)
        elif buf and buf[-1] != "":
            buf.append("")
    if buf or heading:
        sections.append((heading or "Документ", "\n".join(buf).strip()))
    out: list[Passage] = []
    for title, body in sections:
        if not body:
            out.append(Passage(text=title, source=rel))
            continue
        # Paragraph chunks avoid cutting prose arbitrarily; long paragraphs are split by words.
        blocks = re.split(r"\n\s*\n", body)
        current = ""
        pieces: list[str] = []
        for block in blocks:
            if len(current) + len(block) + 2 <= 1800:
                current = (current + "\n\n" + block).strip()
            else:
                if current:
                    pieces.append(current)
                if len(block) > 1800:
                    words = [token[i:i + 1200] for token in block.split() for i in range(0, len(token), 1200)]
                    current = ""
                    part = ""
                    for word in words:
                        if len(part) + len(word) + 1 > 1600:
                            pieces.append(part)
                            part = ""
                        part = (part + " " + word).strip()
                    current = part
                else:
                    current = block
        if current:
            pieces.append(current)
        for piece in pieces:
            out.append(Passage(text=f"{title}\n{piece}", source=rel))
    return out


def _embedding_config():
    base = os.environ.get("PNP_EMBEDDING_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    key = os.environ.get("PNP_EMBEDDING_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if not key:
        raise ValueError("Set PNP_EMBEDDING_API_KEY or OPENAI_API_KEY to build the document index")
    return base.rstrip("/"), key


def _embed(texts: list[str], model: str) -> list[tuple[float, ...]]:
    base, key = _embedding_config()
    vectors: list[tuple[float, ...]] = []
    with httpx.Client(timeout=60) as client:
        for start in range(0, len(texts), 64):
            response = client.post(
                f"{base}/embeddings",
                headers={"Authorization": f"Bearer {key}"},
                json={"model": model, "input": texts[start:start + 64]},
            )
            response.raise_for_status()
            try:
                payload = response.json()
                data = payload["data"]
                if not isinstance(data, list):
                    raise TypeError("data must be a list")
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError("embedding provider returned an invalid response") from exc
            try:
                indexes = [item["index"] for item in data]
                valid_indexes = sorted(indexes) == list(range(len(texts[start:start + 64])))
            except (KeyError, TypeError) as exc:
                raise ValueError("embedding provider returned invalid vector indexes") from exc
            if not valid_indexes:
                raise ValueError("embedding provider returned invalid vector indexes")
            data.sort(key=lambda item: item["index"])
            try:
                batch = [tuple(float(x) for x in item["embedding"]) for item in data]
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("embedding provider returned invalid vectors") from exc
            if len(batch) != len(texts[start:start + 64]):
                raise ValueError("embedding provider returned an unexpected number of vectors")
            vectors.extend(batch)
    _validate_vectors(vectors)
    if any(not any(value for value in vector) for vector in vectors):
        raise ValueError("embedding provider returned a zero vector")
    return vectors


def _validate_vectors(vectors: list[tuple[float, ...]]) -> int:
    if not vectors:
        return 0
    dims = len(vectors[0])
    if dims == 0 or any(len(v) != dims or any(not math.isfinite(x) for x in v) for v in vectors):
        raise ValueError("embedding vectors are empty, inconsistent, or non-finite")
    return dims


def index_documents(storage_path: str | Path, app_id: str, docs: str | Path, embedding_model: str, source_base_url: str | None = None) -> int:
    docs = Path(docs)
    if not docs.is_dir():
        raise ValueError(f"documentation directory not found: {docs}")
    passages = []
    docs_root = docs.resolve()
    for path in sorted(docs.rglob("*.md")):
        if path.is_file() and path.resolve().is_relative_to(docs_root):
            passages.extend(_chunks(Path(path.relative_to(docs)), path.read_text(encoding="utf-8"), source_base_url))
    vectors = _embed([p.text for p in passages], embedding_model) if passages else []
    dims = _validate_vectors(vectors)
    graph = _hnsw(vectors) if vectors else None
    graph_blob = faiss.serialize_index(graph).tobytes() if graph is not None else b""
    generation = uuid4().hex
    db = Path(storage_path)
    db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS rag_passages ("
            "app_id TEXT NOT NULL, ordinal INTEGER NOT NULL, source TEXT NOT NULL, "
            "text TEXT NOT NULL, vector TEXT NOT NULL, dimensions INTEGER NOT NULL, "
            "model TEXT NOT NULL, PRIMARY KEY(app_id, ordinal))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS rag_graphs (app_id TEXT PRIMARY KEY, generation TEXT NOT NULL, "
            "model TEXT NOT NULL, dimensions INTEGER NOT NULL, graph BLOB NOT NULL)"
        )
        # One transaction means provider or write failures preserve the previous complete index.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM rag_passages WHERE app_id = ?", (app_id,))
        conn.executemany(
            "INSERT INTO rag_passages VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (app_id, i, passage.source, passage.text, json.dumps(vector), dims, embedding_model)
                for i, (passage, vector) in enumerate(zip(passages, vectors))
            ],
        )
        conn.execute("DELETE FROM rag_graphs WHERE app_id = ?", (app_id,))
        if graph is not None:
            conn.execute("INSERT INTO rag_graphs VALUES (?, ?, ?, ?, ?)",
                         (app_id, generation, embedding_model, dims, graph_blob))
    return len(passages)


def _load_graph(conn: sqlite3.Connection, db: Path, app_id: str, model: str) -> faiss.Index | None:
    tables = {name for name, in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('rag_passages', 'rag_graphs')"
    )}
    if "rag_passages" not in tables:
        return None
    metadata = None
    if "rag_graphs" in tables:
        metadata = conn.execute(
            "SELECT generation, model, dimensions FROM rag_graphs WHERE app_id = ?", (app_id,)
        ).fetchone()
    if metadata is not None:
        generation, stored_model, dimensions = metadata
    else:
        # Older SQLite files keep the original vectors and may be mounted read-only.
        first = conn.execute(
            "SELECT model, dimensions FROM rag_passages WHERE app_id = ? LIMIT 1", (app_id,)
        ).fetchone()
        if first is None:
            return None
        stored_model, dimensions = first
        stat = db.stat()
        wal = db.with_name(db.name + "-wal")
        try:
            wal_mtime = wal.stat().st_mtime_ns
        except FileNotFoundError:
            wal_mtime = 0
        generation = f"legacy:{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}:{wal_mtime}"
    if stored_model != model:
        raise ValueError("stored index uses a different embedding model; reindex it")

    key = (db, app_id, generation)
    with _CACHE_LOCK:
        if key in _INDEX_CACHE:
            _INDEX_CACHE.move_to_end(key)
            return _INDEX_CACHE[key]
        if metadata is not None:
            blob, = conn.execute("SELECT graph FROM rag_graphs WHERE app_id = ?", (app_id,)).fetchone()
            graph = faiss.deserialize_index(np.frombuffer(blob, dtype=np.uint8))
        else:
            rows = conn.execute(
                "SELECT ordinal, vector, model, dimensions FROM rag_passages "
                "WHERE app_id = ? ORDER BY ordinal", (app_id,)
            )
            vectors = []
            for index, (ordinal, vector, row_model, dims) in enumerate(rows):
                if ordinal != index or row_model != model or dims != dimensions:
                    raise ValueError("stored passages are inconsistent; reindex the documentation")
                vectors.append(tuple(json.loads(vector)))
            graph = _hnsw(vectors)
        if graph.d != dimensions or not graph.ntotal:
            raise ValueError("stored FAISS index is invalid; reindex the documentation")
        _INDEX_CACHE[key] = graph
        if len(_INDEX_CACHE) > _CACHE_LIMIT:
            _INDEX_CACHE.popitem(last=False)
    return graph


def retrieve(storage_path: str | Path, app_id: str, query: str, embedding_model: str) -> list[Passage]:
    """Search an application's HNSW graph and fetch its top matching passages."""
    db = Path(storage_path).resolve()
    if not db.is_file():
        return []
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn, conn:
        conn.execute("BEGIN")
        graph = _load_graph(conn, db, app_id, embedding_model)
        conn.commit()
        if graph is None:
            return []
        vector = _normalized(_embed([query], embedding_model))
        # Do not hold a read transaction while waiting for the embedding provider.
        # Read matching metadata and passages together after the network call.
        conn.execute("BEGIN")
        graph = _load_graph(conn, db, app_id, embedding_model)
        if graph is None:
            return []
        if vector.shape[1] != graph.d:
            raise ValueError("query embedding dimensions do not match the stored index")
        _, labels = graph.search(vector, min(5, graph.ntotal))
        ids = [int(label) for label in labels[0] if label >= 0]
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT ordinal, source, text, vector FROM rag_passages "
            f"WHERE app_id = ? AND ordinal IN ({placeholders})", (app_id, *ids)
        )
        passages = {ordinal: Passage(text, source, tuple(json.loads(vector)))
                    for ordinal, source, text, vector in rows}
        if len(passages) != len(ids):
            raise ValueError("stored index points to missing passages; reindex the documentation")
        return [passages[ordinal] for ordinal in ids]


def main() -> int:
    parser = argparse.ArgumentParser(description="Index an application's Markdown documentation for retrieval.")
    parser.add_argument("--registry", required=True, help="Path to runtime registry")
    parser.add_argument("app_id")
    args = parser.parse_args()
    try:
        # Keep server startup and other runtime commands independent of registry implementation.
        from .registry import load_registry
        registry = load_registry(args.registry)
        app = registry.applications[args.app_id]
        count = index_documents(registry.storage_path, args.app_id, app.docs, registry.embedding_model, getattr(app, "source_base_url", None))
    except (KeyError, OSError, ValueError, httpx.HTTPError) as error:
        print(f"pnp-index: {error}", file=sys.stderr)
        return 1
    print(f"Indexed {count} passages for {args.app_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
