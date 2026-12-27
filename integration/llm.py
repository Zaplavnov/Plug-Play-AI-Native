"""Shared plumbing of the workflow stages: a model that explores a Git snapshot and returns checked JSON."""

import atexit
import json
import os
import sys
import time

from openai import APIConnectionError, APIStatusError

from discover import TOOLS


def strip_fence(text):
    """The JSON of an answer. A model sometimes wraps it in a fence or writes something before it,
    another JSON value included; the answer is then the last complete object of the text."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].removesuffix("```").strip()
    try:
        json.loads(text)
        return text
    except ValueError:
        pass
    decoder, position, last = json.JSONDecoder(), 0, None
    while (start := text.find("{", position)) != -1:
        try:
            _, end = decoder.raw_decode(text, start)
        except ValueError:
            position = start + 1
            continue
        last, position = text[start:end], end
    return last if last is not None else text


# What the stage spent on the model; printed once at exit for report.py to pick up from the stage log.
USAGE = {"requests": 0, "input_tokens": 0, "output_tokens": 0}


@atexit.register
def print_usage():
    if USAGE["requests"]:
        print(f"Расход модели: {json.dumps(USAGE)}", file=sys.stderr, flush=True)


def final_json(text):
    text = (text or "").strip()
    if text.startswith("<think>"):
        _, closing, answer = text.partition("</think>")
        if closing:
            text = answer
    return strip_fence(text)


def ask(client, model, messages, **options):
    """One model call; a transient failure of the provider is retried."""
    if os.environ.get("OPENAI_REASONING_EFFORT"):  # low, medium, high: for models that reason before answering
        options = {"reasoning_effort": os.environ["OPENAI_REASONING_EFFORT"], **options}
    for attempt in range(4):
        try:
            response = client.chat.completions.create(model=model, messages=messages, **options)
            usage = getattr(response, "usage", None)  # not every provider reports it
            USAGE["requests"] += 1
            USAGE["input_tokens"] += getattr(usage, "prompt_tokens", 0) or 0
            USAGE["output_tokens"] += getattr(usage, "completion_tokens", 0) or 0
            return response.choices[0].message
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
