import sqlite3
from pathlib import Path

import pytest

from pnp_runtime import rag
from pnp_runtime.server import Settings, create_app
from pnp_runtime.config import Identity, Rag
from fastapi.testclient import TestClient
import httpx
from test_agent import ScriptedModel


def fake_embed(monkeypatch, fn=None):
    calls = []
    def embed(texts, model):
        calls.append((texts, model))
        vector = fn or (lambda text: (1.0, 0.0) if "alpha" in text.lower() else (0.0, 1.0))
        return [vector(text) for text in texts]
    monkeypatch.setattr(rag, "_embed", embed)
    return calls


def test_index_retrieve_ranks_and_isolates_app(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text("# Alpha\n\nAlpha setup details.\n\n# Beta\n\nBeta usage details.", encoding="utf-8")
    fake_embed(monkeypatch)
    db = tmp_path / "index.sqlite"
    assert rag.index_documents(db, "one", docs, "embed-v1", "https://docs.example/app") == 2
    found = rag.retrieve(db, "one", "alpha", "embed-v1")
    assert found[0].text.startswith("Alpha")
    assert found[0].source == "https://docs.example/app/guide.md"
    assert rag.retrieve(db, "two", "alpha", "embed-v1") == []


def test_faiss_graph_is_persisted_cached_and_replaced(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    guide = docs / "guide.md"
    guide.write_text("# Alpha\n\nOriginal", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    fake_embed(monkeypatch)
    deserialize_index = rag.faiss.deserialize_index
    opened = []

    def load(blob):
        graph = deserialize_index(blob)
        assert isinstance(graph, rag.faiss.IndexHNSWFlat)
        opened.append(graph.ntotal)
        return graph

    monkeypatch.setattr(rag.faiss, "deserialize_index", load)
    rag.index_documents(db, "app", docs, "embed-v1")
    for _ in range(2):
        assert "Original" in rag.retrieve(db, "app", "alpha", "embed-v1")[0].text
    assert opened == [1]
    guide.write_text("# Alpha\n\nUpdated", encoding="utf-8")
    rag.index_documents(db, "app", docs, "embed-v1")
    assert "Updated" in rag.retrieve(db, "app", "alpha", "embed-v1")[0].text
    assert opened == [1, 1]


def test_legacy_vectors_are_reused_without_reembedding_documents(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text("# Alpha\n\nOriginal", encoding="utf-8")
    db = tmp_path / "legacy.sqlite"
    calls = fake_embed(monkeypatch)
    rag.index_documents(db, "app", docs, "embed-v1")
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE rag_graphs")
    calls.clear()
    assert "Original" in rag.retrieve(db, "app", "alpha", "embed-v1")[0].text
    assert calls == [(["alpha"], "embed-v1")]


def test_reindex_provider_failure_preserves_previous_index(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    path = docs / "a.md"
    path.write_text("# Alpha\n\noriginal contents", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    fake_embed(monkeypatch)
    rag.index_documents(db, "app", docs, "embed-v1")
    path.write_text("# Alpha\n\nreplacement contents", encoding="utf-8")
    def fail(*args):
        raise RuntimeError("provider failure")
    monkeypatch.setattr(rag, "_embed", fail)
    with pytest.raises(RuntimeError):
        rag.index_documents(db, "app", docs, "embed-v1")
    with sqlite3.connect(db) as conn:
        assert "original contents" in conn.execute("select text from rag_passages where app_id='app'").fetchone()[0]


def test_missing_index_does_not_embed(tmp_path, monkeypatch):
    calls = fake_embed(monkeypatch)
    assert rag.retrieve(tmp_path / "missing.db", "app", "q", "model") == []
    assert calls == []


def test_existing_runtime_database_without_rag_table_is_empty(tmp_path, monkeypatch):
    db = tmp_path / "runtime.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("create table checkpoints (id text)")
    calls = fake_embed(monkeypatch)
    assert rag.retrieve(db, "app", "q", "model") == []
    assert calls == []


def test_reindex_replaces_rows_and_validates_source_url(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    p = docs / "guide.md"
    p.write_text("# First\n\nFirst text", encoding="utf-8")
    fake_embed(monkeypatch)
    db = tmp_path / "index.sqlite"
    rag.index_documents(db, "app", docs, "model")
    p.write_text("# Second\n\nSecond text", encoding="utf-8")
    rag.index_documents(db, "app", docs, "model")
    with sqlite3.connect(db) as conn:
        rows = conn.execute("select text from rag_passages where app_id='app'").fetchall()
    assert len(rows) == 1 and "Second" in rows[0][0]
    with pytest.raises(ValueError):
        rag.index_documents(db, "app", docs, "model", "javascript:alert(1)")


def test_agent_prompt_marks_passages_untrusted(package):
    import httpx
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage
    from pnp_runtime.agent import build_agent
    from test_executor import client_for, FakeApp

    seen = []
    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self
    model = Model(responses=[AIMessage(content="ok")])
    original = model._generate
    model._generate = lambda messages, *args, **kwargs: (seen.extend(messages), original(messages, *args, **kwargs))[1]
    with client_for(FakeApp({})) as client:
        build_agent(package, client, model, passages=[rag.Passage("Reference body", "https://docs.test/guide")]).invoke({"messages": [("user", "help")]}, {"configurable": {"thread_id": "rag"}})
    assert "недоверенные данные" in seen[0].content
    assert "https://docs.test/guide" in seen[0].content
    assert "используй инструменты приложения" in seen[0].content.lower()


def test_single_app_docs_route_allows_anonymous_and_rejects_unsafe_paths(package, tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text("# Guide\n\nRead me", encoding="utf-8")
    (tmp_path / "outside.md").write_text("secret", encoding="utf-8")
    try:
        (docs / "escape.md").symlink_to(tmp_path / "outside.md")
    except OSError:
        pass
    settings = Settings(package, "http://app.test", ScriptedModel(responses=[]),
                        rag=Rag(index_path=tmp_path / "index.db", docs_path=docs))
    client = TestClient(create_app(settings))
    response = client.get("/docs/guide.md")
    assert response.status_code == 200 and response.text.startswith("# Guide")
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert client.get("/docs/../outside.md").status_code == 404
    if (docs / "escape.md").exists():
        assert client.get("/docs/escape.md").status_code == 404
    assert client.get("/docs/guide.txt").status_code == 404


def test_single_app_docs_route_requires_identity_when_configured(package, tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text("Guide", encoding="utf-8")
    def handler(request):
        if request.url.path == "/api/me" and request.headers.get("cookie") == "alice":
            return httpx.Response(200, json={"user": "alice"})
        return httpx.Response(401)
    settings = Settings(package, "http://app.test", ScriptedModel(responses=[]),
                        identity=Identity(request="GET /api/me", field="user"),
                        rag=Rag(index_path=tmp_path / "index.db", docs_path=docs),
                        transport=httpx.MockTransport(handler))
    client = TestClient(create_app(settings))
    assert client.get("/docs/guide.md").status_code == 401
    assert client.get("/docs/guide.md", headers={"cookie": "alice"}).status_code == 200
