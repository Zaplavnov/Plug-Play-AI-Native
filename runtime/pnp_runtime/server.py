"""HTTP API of the runtime: one AG-UI endpoint that streams agent events.

The application proxies a path of its own origin (for example ``/ai/``) to this
server, so the browser sends the user's credentials along. They are forwarded
to the application API for this request only and are never stored or logged.
"""

import os
from dataclasses import dataclass, field

import httpx
from ag_ui.core.types import RunAgentInput
from ag_ui.encoder import EventEncoder
from ag_ui_langgraph import LangGraphAgent
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from langgraph.checkpoint.memory import InMemorySaver

from .agent import build_agent
from .package import Package, load_package

FORWARDED_HEADERS = ("cookie", "authorization")


@dataclass
class Settings:
    package: Package
    app_base_url: str
    model: object
    app_name: str = "приложение"
    app_description: str = ""
    # Test hook: a transport for the application API client.
    transport: httpx.BaseTransport | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> "Settings":
        from langchain_openai import ChatOpenAI

        missing = [name for name in ("PNP_PACKAGE", "PNP_APP_BASE_URL", "OPENAI_MODEL") if not os.environ.get(name)]
        if missing:
            raise RuntimeError(f"Set environment variables: {', '.join(missing)}")
        return cls(
            package=load_package(os.environ["PNP_PACKAGE"]),
            app_base_url=os.environ["PNP_APP_BASE_URL"],
            model=ChatOpenAI(model=os.environ["OPENAI_MODEL"]),
            app_name=os.environ.get("PNP_APP_NAME", "приложение"),
            app_description=os.environ.get("PNP_APP_DESCRIPTION", ""),
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    checkpointer = InMemorySaver()
    app = FastAPI(title="Plug and Play AI Native runtime")

    @app.post("/agent")
    async def run_agent(input_data: RunAgentInput, request: Request):
        encoder = EventEncoder(accept=request.headers.get("accept"))
        credentials = {
            name: request.headers[name] for name in FORWARDED_HEADERS if name in request.headers
        }

        async def events():
            with httpx.Client(
                base_url=settings.app_base_url, headers=credentials, timeout=30, transport=settings.transport
            ) as client:
                graph = build_agent(
                    settings.package,
                    client,
                    settings.model,
                    app_name=settings.app_name,
                    app_description=settings.app_description,
                    checkpointer=checkpointer,
                )
                agent = LangGraphAgent(
                    name="assistant", graph=graph, emit_interrupt_outcome=True, emit_raw_events=False
                )
                async for event in agent.run(input_data):
                    yield encoder.encode(event)

        return StreamingResponse(
            events(),
            media_type=encoder.get_content_type(),
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/health")
    def health():
        return {"status": "ok", "tools": [op.capability_id for op in settings.package.operations]}

    return app


def main() -> None:
    import uvicorn

    uvicorn.run(
        "pnp_runtime.server:create_app",
        factory=True,
        host=os.environ.get("PNP_HOST", "127.0.0.1"),
        port=int(os.environ.get("PNP_PORT", "8717")),
    )
