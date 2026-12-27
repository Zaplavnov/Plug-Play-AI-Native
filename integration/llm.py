"""Shared plumbing of the workflow stages: a model that explores a Git snapshot and returns checked JSON."""

import json
import sys
import time

from openai import APIConnectionError, APIStatusError

from discover import TOOLS


def strip_fence(text):
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].removesuffix("```").strip()
    return text


def final_json(text):
    text = (text or "").strip()
    if text.startswith("<think>"):
        _, closing, answer = text.partition("</think>")
        if closing:
            text = answer
    return strip_fence(text)


def ask(client, model, messages, **options):
    """One model call; a transient failure of the provider is retried."""
    for attempt in range(4):
        try:
            return client.chat.completions.create(model=model, messages=messages, **options).choices[0].message
        except (APIConnectionError, APIStatusError) as error:
            status = getattr(error, "status_code", None)
            if attempt == 3 or (status is not None and status < 500 and status != 429):
                raise
            print(f"  сбой провайдера, повтор: {str(error)[:120]}", file=sys.stderr, flush=True)
            time.sleep(5 * (attempt + 1))


def explore(client, model, messages, parse, *, snapshot=None, max_rounds=12, repairs=0, label=""):
    """Let the model read the repository, then return ``parse(reply)``.

    ``parse`` raises ``ValueError`` for an answer the model should correct. Without
    ``snapshot`` the model answers from the messages alone.
    ``repairs`` reserves extra rounds after the first tool-free answer request.
    """
    handlers = {} if snapshot is None else {
        "list_files": snapshot.files_matching, "search": snapshot.search, "read": snapshot.read,
    }
    messages = list(messages)
    total_rounds = max_rounds + repairs
    for round_number in range(1, total_rounds + 1):
        allow_tools = round_number < max_rounds or (max_rounds < round_number < total_rounds)
        options = {"tools": TOOLS} if handlers and allow_tools else {}
        print(f"{label}: запрос к модели {round_number}/{total_rounds}", file=sys.stderr, flush=True)
        message = ask(client, model, messages, **options)
        messages.append(message.model_dump(include={"role", "content", "tool_calls"}, exclude_none=True))
        if message.tool_calls:
            for call in message.tool_calls:
                try:
                    result = handlers[call.function.name](**json.loads(call.function.arguments))
                except (KeyError, ValueError, TypeError) as error:
                    result = {"error": str(error)}
                messages.append({
                    "role": "tool", "tool_call_id": call.id, "content": json.dumps(result, ensure_ascii=False),
                })
            continue
        try:
            return parse(final_json(message.content))
        except ValueError as error:
            print(f"{label}: ответ отклонён: {str(error)[:300]}", file=sys.stderr, flush=True)
            if round_number == total_rounds:
                raise ValueError(f"{label}: модель не выдала проверяемый ответ: {error}") from error
            messages.append({
                "role": "user", "content": f"Исправь ошибки и верни полный JSON. Ошибки: {str(error)[:3500]}",
            })
    raise ValueError(f"{label}: лимит запросов исчерпан")
