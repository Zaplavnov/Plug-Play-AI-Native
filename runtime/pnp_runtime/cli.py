"""Console chat with the agent, for trying a package against a running application."""

import argparse
import sys
import uuid

import httpx
from langgraph.types import Command

from .agent import build_agent
from .trace import TraceWriter
from .config import ConfigError, load_config, load_approved_package


def _print_new(messages, seen: int) -> int:
    for message in messages[seen:]:
        if message.type == "ai":
            for call in message.tool_calls:
                print(f"  → {call['name']}({call['args']})", file=sys.stderr)
            if message.text:
                print(f"\nАссистент: {message.text}\n")
        elif message.type == "tool":
            print(f"  ← {str(message.content)[:300]}", file=sys.stderr)
    return len(messages)


def _ask_decisions(interrupts) -> dict:
    decisions = []
    for interrupt in interrupts:
        for request in interrupt.value["action_requests"]:
            print(f"\nТребуется подтверждение: {request.get('description') or request['name']}")
            print(f"  параметры: {request['args']}")
            answer = input("Выполнить? [y/N] ").strip().lower()
            decisions.append({"type": "approve"} if answer in {"y", "yes", "д", "да"} else {"type": "reject"})
    return {"decisions": decisions}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", nargs="?", help="Path to pnp.yaml (default: $PNP_CONFIG or ./pnp.yaml).")
    args = parser.parse_args()
    try:
        settings = load_config(args.config)
        package = load_approved_package(settings)
    except (ConfigError, OSError, ValueError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1

    from .model import make_model

    thread = str(uuid.uuid4())
    config = {"configurable": {"thread_id": thread}}
    if settings.trace.path:
        config["callbacks"] = [TraceWriter(settings.trace.path, thread=thread, content=settings.trace.content)]
    with httpx.Client(base_url=settings.application.base_url, timeout=30) as client:
        agent = build_agent(
            package, client, make_model(settings.model.name, settings.model.base_url),
            app_name=settings.application.name, app_description=settings.application.description,
            max_model_calls=settings.limits.model_calls, max_tool_calls=settings.limits.tool_calls,
            identity_request=settings.application.identity.request if settings.application.identity else None,
        )
        print(f"Инструменты: {', '.join(op.capability_id for op in package.operations)}")
        print("Пустая строка или Ctrl-D — выход.")
        seen = 0
        while True:
            try:
                text = input("Вы: ").strip()
            except EOFError:
                break
            if not text:
                break
            payload = {"messages": [{"role": "user", "content": text}]}
            while True:
                state = agent.invoke(payload, config)
                seen = _print_new(state["messages"], seen)
                interrupts = state.get("__interrupt__")
                if not interrupts:
                    break
                payload = Command(resume=_ask_decisions(interrupts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
