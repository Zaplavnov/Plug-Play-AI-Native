import json

import httpx
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from pnp_runtime import rag
from pnp_runtime.agent import DOC_SEARCH
from pnp_runtime.config import Rag
from pnp_runtime.registry import load_registry
from pnp_runtime.server import Settings, create_app, create_shared_app
from test_agent import ScriptedModel, call
from test_executor import FakeApp
from test_registry import write_registry
from test_server import post


def test_business_action_and_approval_do_not_search_docs(package, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(rag, "retrieve", lambda *args: calls.append(args))
    app = FakeApp({"id": 7, "tags": [], "subtasks": []})
    model = ScriptedModel(responses=[
        call("complete_task_if_subtasks_done", task_id=7), AIMessage(content="завершено")
    ])
    settings = Settings(package, "http://app.test", model, transport=httpx.MockTransport(app),
                        rag=Rag(index_path=tmp_path / "rag.sqlite", docs_path=tmp_path))
    with TestClient(create_app(settings)) as client:
        first = post(client, "r1")[-1]
        assert first["outcome"]["type"] == "interrupt"
        resume = [{"interruptId": first["outcome"]["interrupts"][0]["id"], "status": "resolved",
                   "payload": {"decisions": [{"type": "approve"}]}}]
        assert post(client, "r2", resume=resume)[-1]["type"] == "RUN_FINISHED"
    assert [method for method, _, _ in app.requests] == ["GET", "POST"]
    assert calls == []


def test_shared_rag_tool_only_searches_the_authenticated_app(package, tmp_path, monkeypatch):
    registry = load_registry(write_registry(tmp_path))
    calls = []
    embedding_calls = []
    docs = registry.applications["alpha"].docs
    (docs / "export.md").write_text("# Экспорт\n\nОписание экспорта", encoding="utf-8")
    other_docs = tmp_path / "other"
    other_docs.mkdir()
    (other_docs / "foreign.md").write_text("# Экспорт\n\nДругой проект", encoding="utf-8")

    def embed(texts, model):
        embedding_calls.append(texts)
        return [(1.0, 0.0) for _ in texts]

    monkeypatch.setattr(rag, "_embed", embed)
    rag.index_documents(registry.storage_path, "alpha", docs, registry.embedding_model, "/ai/docs")
    rag.index_documents(registry.storage_path, "other", other_docs, registry.embedding_model, "/ai/docs")
    embedding_calls.clear()

    def retrieve(storage, app_id, query, model):
        calls.append((storage, app_id, query, model))
        return rag.retrieve(storage, app_id, query, model)

    model = ScriptedModel(responses=[
        AIMessage(content="Здравствуйте"),
        call(DOC_SEARCH, query="экспорт CSV"),
        AIMessage(content="[Документ](/ai/docs/export.md)"),
    ])
    settings = Settings(package, "http://app.test", model)
    headers = {"accept": "text/event-stream", "x-pnp-app-id": "alpha",
               "x-pnp-session-id": "s1"}

    def run(client, run_id, user_text):
        response = client.post("/agent", headers=headers, json={
            "threadId": run_id, "runId": run_id, "state": {}, "tools": [], "context": [],
            "forwardedProps": {}, "messages": [{"id": run_id, "role": "user", "content": user_text}],
        })
        assert response.status_code == 200
        return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]

    with TestClient(create_shared_app(registry, settings_by_app={"alpha": settings}, retrieve_fn=retrieve)) as client:
        assert run(client, "greet", "Привет")[-1]["type"] == "RUN_FINISHED"
        assert calls == embedding_calls == []
        events = run(client, "docs", "Как экспортировать?")
        assert events[-1]["type"] == "RUN_FINISHED"
        result, = [event for event in events if event["type"] == "TOOL_CALL_RESULT"]
        assert "/ai/docs/export.md" in result["content"] and "foreign.md" not in result["content"]
        assert calls == [(registry.storage_path, "alpha", "экспорт CSV", registry.embedding_model)]
        assert embedding_calls == [["экспорт CSV"]]
