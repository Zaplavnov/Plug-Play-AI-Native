"""HTTP API of the runtime: one AG-UI endpoint that streams agent events.

The application proxies a path of its own origin (for example ``/ai/``) to this
server, so the browser sends the user's credentials along. They are forwarded
to the application API for this request only and are never stored or logged.
"""

import argparse
import asyncio
import json
import sys
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx
from ag_ui.core.types import RunAgentInput
from ag_ui.core.events import RunErrorEvent, RunStartedEvent
from ag_ui.encoder import EventEncoder
from ag_ui_langgraph import LangGraphAgent
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from langgraph.checkpoint.memory import InMemorySaver

from .agent import MAX_MODEL_CALLS, MAX_TOOL_CALLS, build_agent
from .config import Config, ConfigError, Identity, Rag, Server, load_config, load_approved_package
from .executor import AGENT_HEADERS
from .tools import signed_in_user
from .package import Package
from .trace import TraceWriter
from .registry import Registry, load_registry, workspace_application

FORWARDED_HEADERS = ("cookie", "authorization")


@dataclass
class Settings:
    package: Package
    app_base_url: str
    model: object
    app_name: str = "РїСЂРёР»РѕР¶РµРЅРёРµ"
    app_description: str = ""
    max_model_calls: int = MAX_MODEL_CALLS
    max_tool_calls: int = MAX_TOOL_CALLS
    identity: Identity | None = None
    storage_path: Path | None = None
    audit_path: Path | None = None
    trace_path: Path | None = None
    trace_content: bool = False
    rag: Rag | None = None
    # Test hook: a transport for the application API client.
    transport: httpx.BaseTransport | None = field(default=None, repr=False)

    @classmethod
    def from_config(cls, config: Config) -> "Settings":
        from .model import make_model

        return cls(
            package=load_approved_package(config),
            app_base_url=config.application.base_url,
            model=make_model(config.model.name, config.model.base_url),
            app_name=config.application.name,
            app_description=config.application.description,
            max_model_calls=config.limits.model_calls,
            max_tool_calls=config.limits.tool_calls,
            identity=config.application.identity,
            storage_path=config.storage.path,
            audit_path=config.audit.path,
            trace_path=config.trace.path,
            trace_content=config.trace.content,
            rag=config.rag,
        )


class AuditLog:
    """Append-only JSON Lines record of what the assistant did in the application."""

    def __init__(self, path: Path | None):
        self._path = path
        self._lock = threading.Lock()

    def writer(self, *, user: str | None, thread: str):
        if not self._path:
            return None

        def write(record: dict) -> None:
            line = json.dumps(
                {"time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                 "user": user, "thread": thread, **record},
                ensure_ascii=False,
            )
            with self._lock, self._path.open("a", encoding="utf-8") as file:
                file.write(line + "\n")

        return write


def create_app(settings: Settings) -> FastAPI:
    store = {"checkpointer": InMemorySaver()}
    audit_log = AuditLog(settings.audit_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not settings.storage_path:
            yield
            return
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        async with AsyncSqliteSaver.from_conn_string(str(settings.storage_path)) as saver:
            store["checkpointer"] = saver
            yield

    app = FastAPI(title="Plug and Play AI Native runtime", lifespan=lifespan)

    def app_client(credentials: dict) -> httpx.Client:
        return httpx.Client(
            base_url=settings.app_base_url, headers=credentials, timeout=30, transport=settings.transport
        )

    search_docs = None
    if settings.rag:
        from .rag import SINGLE_APP_RAG_ID, retrieve

        rag = settings.rag

        def search_docs(query: str):
            return retrieve(rag.index_path, SINGLE_APP_RAG_ID, query, rag.embedding_model)

    @app.post("/agent")
    async def run_agent(input_data: RunAgentInput, request: Request):
        encoder = EventEncoder(accept=request.headers.get("accept"))
        credentials = {
            name: request.headers[name] for name in FORWARDED_HEADERS if name in request.headers
        }
        user = None
        if settings.identity:
            def identify():
                with app_client(credentials) as client:
                    return signed_in_user(settings.identity, client)

            try:
                user = await run_in_threadpool(identify)
            except (httpx.HTTPError, ValueError):
                return JSONResponse({"error": "the application is unavailable"}, status_code=502)
            if user is None:
                return JSONResponse({"error": "sign in to the application first"}, status_code=401)

        # A conversation belongs to the user who started it: the same thread id
        # sent by another user addresses a different, empty conversation.
        public_thread = input_data.thread_id
        thread = f"{user}:{public_thread}" if user is not None else public_thread
        scoped_input = input_data.model_copy(update={"thread_id": thread})

        async def events():
            with app_client(credentials) as client:
                kwargs = dict(
                    app_name=settings.app_name,
                    app_description=settings.app_description,
                    checkpointer=store["checkpointer"],
                    max_model_calls=settings.max_model_calls,
                    max_tool_calls=settings.max_tool_calls,
                    audit=audit_log.writer(user=user, thread=public_thread),
                    identity_request=settings.identity.request if settings.identity else None,
                    user=user,
                    search_docs=search_docs,
                )
                graph = build_agent(
                    settings.package,
                    client,
                    settings.model,
                    **kwargs,
                )
                if settings.trace_path:
                    graph = graph.with_config({"callbacks": [TraceWriter(
                        settings.trace_path, thread=public_thread, user=user, content=settings.trace_content
                    )]})
                agent = LangGraphAgent(
                    name="assistant", graph=graph, emit_interrupt_outcome=True, emit_raw_events=False
                )
                async for event in agent.run(scoped_input):
                    if getattr(event, "thread_id", None) == thread:
                        event = event.model_copy(update={"thread_id": public_thread})
                    yield encoder.encode(event)

        return StreamingResponse(
            events(),
            media_type=encoder.get_content_type(),
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/whoami")
    def whoami(request: Request):
        """Whose credentials reach the assistant by this route: a check that the chat acts as the signed-in user."""
        if not settings.identity:
            # The application has no request that tells who the user is: there is nothing to compare with.
            return {"user": None, "identity": False}
        credentials = {name: request.headers[name] for name in FORWARDED_HEADERS if name in request.headers}
        try:
            with app_client(credentials) as client:
                user = signed_in_user(settings.identity, client)
        except (httpx.HTTPError, ValueError):
            return JSONResponse({"error": "the application is unavailable"}, status_code=502)
        if user is None:
            return JSONResponse({"error": "sign in to the application first"}, status_code=401)
        return {"user": user}

    @app.get("/health")
    def health():
        return {"status": "ok", "tools": [op.capability_id for op in settings.package.operations],
                # What the chat shows instead of tool names: the user reads actions, not identifiers.
                "titles": {op.capability_id: op.title for op in settings.package.operations}}

    @app.get("/docs/{doc_path:path}")
    def document(doc_path: str, request: Request):
        if not settings.rag:
            return JSONResponse({"error": "documentation is not configured"}, status_code=404)
        if "\\" in doc_path or "\x00" in doc_path:
            return JSONResponse({"error": "document not found"}, status_code=404)
        if settings.identity:
            credentials = {name: request.headers[name] for name in FORWARDED_HEADERS if name in request.headers}
            try:
                with app_client(credentials) as client:
                    user = signed_in_user(settings.identity, client)
            except (httpx.HTTPError, ValueError):
                return JSONResponse({"error": "the application is unavailable"}, status_code=502)
            if user is None:
                return JSONResponse({"error": "sign in to the application first"}, status_code=401)
        docs_root = settings.rag.docs_path.resolve()
        candidate = (docs_root / doc_path).resolve()
        if not candidate.is_relative_to(docs_root) or candidate.suffix.lower() != ".md" or not candidate.is_file():
            return JSONResponse({"error": "document not found"}, status_code=404)
        return PlainTextResponse(candidate.read_text(encoding="utf-8"), headers={
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
        })

    return app


def _scope_thread_id(app_id: str, principal_kind: str, principal: str, public_thread: str) -> str:
    """Encode a scope tuple without delimiter ambiguity or collisions."""
    return json.dumps([app_id, principal_kind, principal, public_thread], ensure_ascii=False,
                      separators=(",", ":"))


def create_shared_app(
    registry: Registry,
    *,
    settings_by_app: dict[str, Settings] | None = None,
    retrieve_fn=None,
) -> FastAPI:
    """Serve isolated agents on a private network shared with trusted application proxies."""
    if retrieve_fn is None:
        from .rag import retrieve

        retrieve_fn = retrieve
    settings_map = dict(settings_by_app or {})
    for app_id, entry in registry.applications.items():
        if app_id not in settings_map:
            settings_map[app_id] = Settings.from_config(load_config(entry.config, prefer_file_model=True))
    if set(settings_map) != set(registry.applications):
        raise ConfigError("settings_by_app must contain exactly the registry application IDs")
    audit_logs: dict[Path | None, AuditLog] = {}
    store = {"checkpointer": InMemorySaver()}
    locks: dict[str, tuple[asyncio.Lock, int]] = {}
    locks_guard = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        registry.storage_path.parent.mkdir(parents=True, exist_ok=True)
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        async with AsyncSqliteSaver.from_conn_string(str(registry.storage_path)) as saver:
            store["checkpointer"] = saver
            yield

    app = FastAPI(title="Plug and Play AI Native shared runtime", lifespan=lifespan)

    def resolve_application(request: Request):
        app_id = request.headers.get("x-pnp-app-id", "")
        if not app_id:
            raise HTTPException(400, "X-PNP-App-ID is required")
        if app_id in settings_map:
            return app_id, settings_map[app_id], app_id
        if registry.workspace is None:
            raise HTTPException(404, "unknown application")
        try:
            entry = workspace_application(registry.workspace, app_id)
        except (KeyError, FileNotFoundError):
            raise HTTPException(404, "unknown application") from None
        except (OSError, ValueError, TypeError):
            raise HTTPException(503, "application is not ready") from None
        try:
            settings = Settings.from_config(load_config(entry.config, prefer_file_model=True))
        except (OSError, ValueError):
            raise HTTPException(503, "application configuration is unavailable") from None
        return app_id, settings, entry.rag_id or app_id

    def app_client(settings: Settings, credentials: dict) -> httpx.Client:
        return httpx.Client(base_url=settings.app_base_url, headers=credentials,
                            timeout=30, transport=settings.transport)

    def principal_for(request: Request, settings: Settings, credentials: dict):
        if settings.identity:
            try:
                with app_client(settings, credentials) as client:
                    return signed_in_user(settings.identity, client), "user"
            except (httpx.HTTPError, ValueError):
                return "__application_unavailable__", "error"
        session_id = request.headers.get("x-pnp-session-id")
        if not session_id:
            return None, "session"
        return session_id, "session"

    @app.post("/agent")
    async def run_agent(input_data: RunAgentInput, request: Request):
        app_id, settings, rag_id = await run_in_threadpool(resolve_application, request)
        credentials = {name: request.headers[name] for name in FORWARDED_HEADERS if name in request.headers}
        principal, kind = await run_in_threadpool(principal_for, request, settings, credentials)
        if kind == "error":
            return JSONResponse({"error": "the application is unavailable"}, status_code=502)
        if principal is None and kind == "session":
            return JSONResponse({"error": "trusted proxy session is required"}, status_code=401)
        if settings.identity and not principal:
            return JSONResponse({"error": "sign in to the application first"}, status_code=401)
        public_thread = input_data.thread_id
        thread = _scope_thread_id(rag_id, kind, str(principal), public_thread)
        scoped_input = input_data.model_copy(update={
            "thread_id": thread, "state": {}, "tools": [], "context": [], "forwarded_props": None,
        })
        encoder = EventEncoder(accept=request.headers.get("accept"))

        def search_docs(query: str):
            return retrieve_fn(registry.storage_path, rag_id, query, registry.embedding_model)

        if settings.audit_path not in audit_logs:
            audit_logs[settings.audit_path] = AuditLog(settings.audit_path)
        audit_log = audit_logs[settings.audit_path]

        async def events():
            async with locks_guard:
                lock, users = locks.get(thread, (asyncio.Lock(), 0))
                locks[thread] = (lock, users + 1)
            try:
                async with lock:
                    with app_client(settings, credentials) as client:
                        kwargs = dict(
                            app_name=settings.app_name,
                            app_description=settings.app_description,
                            checkpointer=store["checkpointer"],
                            max_model_calls=settings.max_model_calls,
                            max_tool_calls=settings.max_tool_calls,
                            audit=audit_log.writer(
                                user=str(principal) if kind == "user" else None, thread=public_thread
                            ),
                            identity_request=settings.identity.request if settings.identity else None,
                            user=str(principal) if kind == "user" else None,
                            search_docs=search_docs if retrieve_fn is not False else None,
                        )
                        graph = build_agent(settings.package, client, settings.model, **kwargs)
                        if input_data.resume:
                            snapshot = await graph.aget_state({"configurable": {"thread_id": thread}})
                            pending = {
                                interrupt.id
                                for task in (snapshot.tasks if snapshot else ())
                                for interrupt in getattr(task, "interrupts", ())
                            }
                            supplied = [entry.interrupt_id for entry in input_data.resume]
                            if not pending or len(supplied) != len(set(supplied)) or set(supplied) != pending:
                                yield encoder.encode(RunStartedEvent(
                                    threadId=public_thread, runId=input_data.run_id,
                                    protocolVersion=input_data.protocol_version,
                                    parentRunId=input_data.parent_run_id,
                                ))
                                error = RunErrorEvent(
                                    message="approval does not match a pending action in this conversation",
                                    code="INVALID_RESUME",
                                    threadId=public_thread,
                                    runId=input_data.run_id,
                                )
                                yield encoder.encode(error)
                                return
                        if settings.trace_path:
                            graph = graph.with_config({"callbacks": [TraceWriter(
                                settings.trace_path, thread=public_thread,
                                user=str(principal) if kind == "user" else None,
                                content=settings.trace_content
                            )]})
                        agent = LangGraphAgent(name="assistant", graph=graph,
                                               emit_interrupt_outcome=True, emit_raw_events=False)
                        async for event in agent.run(scoped_input):
                            if getattr(event, "thread_id", None) == thread:
                                event = event.model_copy(update={"thread_id": public_thread})
                            yield encoder.encode(event)
            finally:
                async with locks_guard:
                    current, users = locks[thread]
                    if users == 1:
                        del locks[thread]
                    else:
                        locks[thread] = (current, users - 1)

        return StreamingResponse(events(), media_type=encoder.get_content_type(),
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/whoami")
    async def whoami(request: Request):
        app_id, settings, _ = await run_in_threadpool(resolve_application, request)
        credentials = {name: request.headers[name] for name in FORWARDED_HEADERS if name in request.headers}
        principal, kind = await run_in_threadpool(principal_for, request, settings, credentials)
        if kind == "error":
            return JSONResponse({"error": "the application is unavailable"}, status_code=502)
        if principal is None and kind == "session":
            return JSONResponse({"error": "trusted proxy session is required"}, status_code=401)
        if settings.identity and not principal:
            return JSONResponse({"error": "sign in to the application first"}, status_code=401)
        return {"app_id": app_id, "user": str(principal) if kind == "user" else None,
                "session_present": bool(principal) if kind == "session" else None,
                "identity": bool(settings.identity)}

    @app.get("/health")
    def health(request: Request):
        app_id, settings, _ = resolve_application(request)
        return {"status": "ok", "app_id": app_id,
                "tools": [op.capability_id for op in settings.package.operations],
                "titles": {op.capability_id: op.title for op in settings.package.operations}}

    return app


def main() -> int:
    import uvicorn

    parser = argparse.ArgumentParser(description="Serve an assistant for one application or a shared registry.")
    parser.add_argument("config", nargs="?", help="Path to pnp.yaml (default: $PNP_CONFIG or ./pnp.yaml).")
    parser.add_argument("--registry", help="Path to a shared-runtime registry YAML file.")
    parser.add_argument("--workspace", type=Path, help="Serve projects published by the panel in this workspace.")
    parser.add_argument("--host", help="Override the listen address. Shared mode requires a private network.")
    args = parser.parse_args()
    try:
        if args.workspace and (args.registry or args.config):
            parser.error("--workspace cannot be combined with a registry or a single application config")
        if args.registry or args.workspace:
            if args.workspace:
                workspace = args.workspace.resolve()
                registry = Registry({}, workspace / "runtime.sqlite3", Server(), workspace=workspace)
            else:
                registry = load_registry(args.registry)
            uvicorn.run(create_shared_app(registry), host=args.host or registry.server.host,
                        port=registry.server.port, workers=1)
            return 0
        config = load_config(args.config)
        settings = Settings.from_config(config)
    except (ConfigError, OSError, ValueError) as error:
        print(f"РћС€РёР±РєР°: {error}", file=sys.stderr)
        return 1
    uvicorn.run(create_app(settings), host=args.host or config.server.host, port=config.server.port)
    return 0
