"""Trace of a conversation: every model call and tool call with timing and token usage.

One JSON object per line. Message texts are left out unless ``content`` is on,
because they may hold the user's data.
"""

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult

_lock = threading.Lock()
MAX_TEXT = 4000


class TraceWriter(BaseCallbackHandler):
    """Callback handler for one agent run; pass it in ``config["callbacks"]``."""

    def __init__(self, path: Path, *, thread: str, user: str | None = None, content: bool = False):
        self._path = path
        self._base = {"thread": thread, "user": user}
        self._content = content
        self._started: dict[UUID, tuple[float, dict]] = {}

    def _write(self, record: dict) -> None:
        line = json.dumps(
            {"time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **self._base, **record},
            ensure_ascii=False, default=str,
        )
        with _lock, self._path.open("a", encoding="utf-8") as file:
            file.write(line + "\n")

    def _finish(self, run_id: UUID, **fields) -> None:
        started, record = self._started.pop(run_id, (time.monotonic(), {}))
        self._write({**record, "seconds": round(time.monotonic() - started, 3), **fields})

    # --- model ---

    def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs: Any) -> None:
        record = {"kind": "model", "messages": sum(len(batch) for batch in messages)}
        if self._content:
            record["input"] = [str(message.content)[:MAX_TEXT] for batch in messages for message in batch]
        self._started[run_id] = (time.monotonic(), record)

    def on_llm_end(self, response: LLMResult, *, run_id, **kwargs: Any) -> None:
        message = response.generations[0][0].message if response.generations and response.generations[0] else None
        usage = getattr(message, "usage_metadata", None) or {}
        fields = {
            "model": (getattr(message, "response_metadata", None) or {}).get("model_name"),
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "tool_calls": [call["name"] for call in getattr(message, "tool_calls", None) or []],
        }
        if self._content and message is not None:
            fields["output"] = str(message.content)[:MAX_TEXT]
        self._finish(run_id, **fields)

    def on_llm_error(self, error, *, run_id, **kwargs: Any) -> None:
        self._finish(run_id, error=f"{type(error).__name__}: {error}"[:500])

    # --- tools ---

    def on_tool_start(self, serialized, input_str, *, run_id, inputs=None, **kwargs: Any) -> None:
        record = {"kind": "tool", "name": (serialized or {}).get("name")}
        if self._content:
            record["input"] = inputs if inputs is not None else str(input_str)[:MAX_TEXT]
        self._started[run_id] = (time.monotonic(), record)

    def on_tool_end(self, output, *, run_id, **kwargs: Any) -> None:
        text = str(getattr(output, "content", output))
        fields = {}
        try:  # operation tools answer with JSON that has status and, on failure, a typed error
            outcome = json.loads(text)
            fields = {"status": outcome.get("status"), "error": outcome.get("error")}
        except (ValueError, AttributeError):
            pass
        if self._content:
            fields["output"] = text[:MAX_TEXT]
        self._finish(run_id, **fields)

    def on_tool_error(self, error, *, run_id, **kwargs: Any) -> None:
        self._finish(run_id, error=f"{type(error).__name__}: {error}"[:500])


def summarize(path: Path) -> dict:
    """Totals of a trace file: how much the assistant costs and where the time goes."""
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    models = [record for record in records if record["kind"] == "model"]
    tools: dict[str, dict] = {}
    for record in records:
        if record["kind"] != "tool":
            continue
        entry = tools.setdefault(record.get("name") or "?", {"calls": 0, "not_completed": 0, "seconds": 0.0})
        entry["calls"] += 1
        entry["not_completed"] += record.get("status") not in ("completed", None) or bool(record.get("error"))
        entry["seconds"] = round(entry["seconds"] + record["seconds"], 3)
    return {
        "threads": len({record["thread"] for record in records}),
        "model_calls": len(models),
        "model_errors": sum(1 for record in models if record.get("error")),
        "input_tokens": sum(record.get("input_tokens") or 0 for record in models),
        "output_tokens": sum(record.get("output_tokens") or 0 for record in models),
        "model_seconds": round(sum(record["seconds"] for record in models), 2),
        "tools": dict(sorted(tools.items(), key=lambda item: -item[1]["calls"])),
    }


def main() -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Summarize a trace file written by the runtime.")
    parser.add_argument("trace", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(summarize(args.trace), ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    return 0
