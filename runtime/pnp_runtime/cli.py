"""Console chat with the agent, for trying a package against a running application."""

import argparse
import os
import sys
import uuid

import httpx
from langgraph.types import Command

from .agent import build_agent
from .package import load_package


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
    parser.add_argument("package", help="Path to the reviewed integration package (JSON).")
    parser.add_argument("--base-url", default=os.environ.get("PNP_APP_BASE_URL"),
                        help="Application API base URL, e.g. http://127.0.0.1:1717")
    parser.add_argument("--model", default=os.environ.get("OPENAI_MODEL"),
                        help="Chat model name for the OpenAI-compatible API.")
    parser.add_argument("--app-name", default=os.environ.get("PNP_APP_NAME", "приложение"))
    parser.add_argument("--app-description", default=os.environ.get("PNP_APP_DESCRIPTION", ""))
    args = parser.parse_args()
    if not args.base_url:
        parser.error("Specify --base-url or set PNP_APP_BASE_URL.")
    if not args.model:
        parser.error("Specify --model or set OPENAI_MODEL.")

    from langchain_openai import ChatOpenAI

    package = load_package(args.package)
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}
    with httpx.Client(base_url=args.base_url, timeout=30) as client:
        agent = build_agent(
            package, client, ChatOpenAI(model=args.model),
            app_name=args.app_name, app_description=args.app_description,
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
