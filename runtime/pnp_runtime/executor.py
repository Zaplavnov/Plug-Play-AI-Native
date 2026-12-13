"""Deterministic executor of integration package operations.

An operation is a short list of HTTP steps. The executor resolves every value
(tool input, constant, field of an earlier response), checks guards and sends
the requests through the given ``httpx.Client``. No model is involved here.
"""

import re
from typing import Any
from urllib.parse import quote

import httpx

from .package import AppendUnique, Constant, InputValue, Operation, ResponseField

_TYPES = {"integer": int, "string": str, "boolean": bool}
_SEGMENT = re.compile(r"[A-Za-z0-9_-]+")
_PLACEHOLDER = re.compile(r":([A-Za-z][A-Za-z0-9_]*)")


# Sent with every request to the application, so its logs can tell the
# assistant's actions from the user's own.
AGENT_HEADERS = {"X-PNP-Agent": "assistant"}


def error_code(http_status: int) -> str:
    """Stable error type the model can act on, whatever the application returns."""
    if http_status in (401, 403):
        return "FORBIDDEN"
    if http_status == 404:
        return "NOT_FOUND"
    if http_status == 409:
        return "CONFLICT"
    if http_status in (408, 425, 429) or http_status >= 500:
        return "TEMPORARY_FAILURE"
    return "INVALID_ARGUMENT"


class OperationError(ValueError):
    """The operation cannot be executed as requested."""


def _value_of(value, inputs: dict, responses: dict) -> Any:
    if isinstance(value, InputValue):
        return inputs[value.name]
    if isinstance(value, Constant):
        return value.value
    if isinstance(value, ResponseField):
        response = responses[value.step]
        if not isinstance(response, dict) or value.field not in response:
            raise OperationError(f"step {value.step} returned no field {value.field!r}")
        return response[value.field]
    if isinstance(value, AppendUnique):
        existing = _value_of(value.source, inputs, responses)
        item = _value_of(value.item, inputs, responses)
        if not isinstance(existing, list) or not all(isinstance(part, str) for part in [*existing, item]):
            raise OperationError("append_unique requires a list of strings and a string")
        if item.casefold() in {part.casefold() for part in existing}:
            return existing
        return [*existing, item]
    raise TypeError(f"unknown value expression: {type(value)}")


def check_inputs(operation: Operation, inputs: dict) -> None:
    if set(inputs) != set(operation.inputs):
        raise OperationError(f"{operation.capability_id}: required inputs are {sorted(operation.inputs)}")
    for name, field in operation.inputs.items():
        if type(inputs[name]) is not _TYPES[field.type]:
            raise OperationError(f"{operation.capability_id}: {name} must be {field.type}")


def run_operation(operation: Operation, inputs: dict, client: httpx.Client) -> dict:
    """Run one operation and return its outcome.

    ``client`` carries the application base URL and the caller's credentials.
    The result always has ``status``: ``completed``, ``blocked_by_condition``
    or ``http_error`` (with a typed ``error``); ``trace`` lists the requests
    that were actually sent.
    """
    check_inputs(operation, inputs)
    responses: dict[str, Any] = {}
    trace: list[dict] = []
    result = None
    for step in operation.steps:
        guard = step.only_if_all_true
        if guard:
            items = _value_of(guard.source, inputs, responses)
            if not isinstance(items, list):
                raise OperationError(f"{step.id}: guard requires a list")
            if not all(isinstance(item, dict) and item.get(guard.field) is True for item in items):
                return {
                    "status": "blocked_by_condition",
                    "condition": f"every item of {guard.source.step}.{guard.source.field} must have {guard.field} = true",
                    "trace": trace,
                }
        params = {name: str(_value_of(value, inputs, responses)) for name, value in step.path_params.items()}
        if any(not _SEGMENT.fullmatch(value) for value in params.values()):
            raise OperationError(f"{step.id}: route argument must be a single path segment")
        path = _PLACEHOLDER.sub(lambda match: quote(params[match[1]], safe=""), step.path)
        body = None
        if step.body is not None:
            body = {key: _value_of(value, inputs, responses) for key, value in step.body.items()}
        reply = client.request(step.method, path, json=body, headers=AGENT_HEADERS)
        trace.append({"step": step.id, "method": step.method, "path": path, "http_status": reply.status_code})
        if not reply.is_success:
            return {
                "status": "http_error",
                "error": error_code(reply.status_code),
                "step": step.id,
                "http_status": reply.status_code,
                "body": reply.text[:1000],
                "trace": trace,
            }
        try:
            result = reply.json() if reply.content else None
        except ValueError:
            result = reply.text
        responses[step.id] = result
    return {"status": "completed", "result": result, "trace": trace}
