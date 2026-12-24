"""HTTP API of the runtime: one AG-UI endpoint that streams agent events.

The application proxies a path of its own origin (for example ``/ai/``) to this
server, so the browser sends the user's credentials along. They are forwarded
to the application API for this request only and are never stored or logged.
"""

import argparse
import json
import sys
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx
from ag_ui.core.types import RunAgentInput
from ag_ui.encoder import EventEncoder
from ag_ui_langgraph import LangGraphAgent
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, StreamingResponse
from langgraph.checkpoint.memory import InMemorySaver

from .agent import MAX_MODEL_CALLS, MAX_TOOL_CALLS, build_agent
from .config import Config, ConfigError, Identity, load_config, load_approved_package
from .executor import AGENT_HEADERS
from .package import Package
from .trace import TraceWriter

FORWARDED_HEADERS = ("cookie", "authorization")


@dataclass
class Settings:
    package: Package
    app_base_url: str
    model: object
    app_name: str = "приложение"
    app_description: str = ""
    max_model_calls: int = MAX_MODEL_CALLS
    max_tool_calls: int = MAX_TOOL_CALLS
    identity: Identity | None = None
    storage_path: Path | None = None
    audit_path: Path | None = None
    trace_path: Path | None = None
    trace_content: bool = False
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


def _current_user(identity: Identity, client: httpx.Client) -> str | None:
    """Ask the application who the forwarded credentials belong to."""
    reply = client.get(identity.request.split(" ", 1)[1], headers=AGENT_HEADERS)
    if reply.status_code >= 400:
        return None
    value = reply.json()
    try:
        for part in identity.field.split("."):
            value = value[part]
    except (KeyError, TypeError):
        return None
    return str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else None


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
                    return _current_user(settings.identity, client)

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
                graph = build_agent(
                    settings.package,
                    client,
                    settings.model,
                    app_name=settings.app_name,
                    app_description=settings.app_description,
                    checkpointer=store["checkpointer"],
                    max_model_calls=settings.max_model_calls,
                    max_tool_calls=settings.max_tool_calls,
                    audit=audit_log.writer(user=user, thread=public_thread),
                    identity_request=settings.identity.request if settings.identity else None,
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
            return {"user": None}
        credentials = {name: request.headers[name] for name in FORWARDED_HEADERS if name in request.headers}
        try:
            with app_client(credentials) as client:
                user = _current_user(settings.identity, client)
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

    return app


def main() -> int:
    import uvicorn

    parser = argparse.ArgumentParser(description="Serve the assistant for one application.")
    parser.add_argument("config", nargs="?", help="Path to pnp.yaml (default: $PNP_CONFIG or ./pnp.yaml).")
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        settings = Settings.from_config(config)
    except (ConfigError, OSError, ValueError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    uvicorn.run(create_app(settings), host=config.server.host, port=config.server.port)
    return 0
