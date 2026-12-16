"""HTTP API of the runtime: one AG-UI endpoint that streams agent events.

The application proxies a path of its own origin (for example ``/ai/``) to this
server, so the browser sends the user's credentials along. They are forwarded
to the application API for this request only and are never stored or logged.
"""

import argparse
import sys
from dataclasses import dataclass, field

import httpx
from ag_ui.core.types import RunAgentInput
from ag_ui.encoder import EventEncoder
from ag_ui_langgraph import LangGraphAgent
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from langgraph.checkpoint.memory import InMemorySaver

from .agent import MAX_MODEL_CALLS, MAX_TOOL_CALLS, build_agent
from .config import Config, ConfigError, load_config, load_reviewed_package
from .package import Package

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
    # Test hook: a transport for the application API client.
    transport: httpx.BaseTransport | None = field(default=None, repr=False)

    @classmethod
    def from_config(cls, config: Config) -> "Settings":
        from .model import make_model

        return cls(
            package=load_reviewed_package(config),
            app_base_url=config.application.base_url,
            model=make_model(config.model.name, config.model.base_url),
            app_name=config.application.name,
            app_description=config.application.description,
            max_model_calls=config.limits.model_calls,
            max_tool_calls=config.limits.tool_calls,
        )


def create_app(settings: Settings) -> FastAPI:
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
                    max_model_calls=settings.max_model_calls,
                    max_tool_calls=settings.max_tool_calls,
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
