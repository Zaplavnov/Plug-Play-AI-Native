"""Deterministic executor of integration package operations.

An operation is a short list of HTTP steps. The executor resolves every value
(tool input, constant, field of an earlier response), checks guards and sends
the requests through the given ``httpx.Client``. No model is involved here.
"""

import re
from typing import Any
from urllib.parse import quote

import httpx

from .package import AppendUnique, Constant, CurrentUser, InputValue, Operation, ResponseField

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


# The value of an optional input the caller left out: the request field is not sent.
_OMITTED = object()


def _value_of(value, inputs: dict, responses: dict, user: str | None = None) -> Any:
    if isinstance(value, CurrentUser):
        if user is None:
            raise OperationError("the application did not say who the user is")
        if value.field:
            found = getattr(user, "profile", None)
            try:
                for part in value.field.split("."):
                    found = found[part]
            except (KeyError, TypeError, IndexError):
                raise OperationError(f"the application's answer about the user has no field {value.field!r}") from None
            if not isinstance(found, (str, int)) or isinstance(found, bool):
                raise OperationError(f"field {value.field!r} of the user is not a plain value")
            return found
        return int(user) if user.isdecimal() else user
    if isinstance(value, InputValue):
        return inputs.get(value.name, _OMITTED)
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
        if item is _OMITTED:
            return _OMITTED
        if not isinstance(existing, list) or not all(isinstance(part, str) for part in [*existing, item]):
            raise OperationError("append_unique requires a list of strings and a string")
        if item.casefold() in {part.casefold() for part in existing}:
            return existing
        return [*existing, item]
    raise TypeError(f"unknown value expression: {type(value)}")


def check_inputs(operation: Operation, inputs: dict) -> None:
    required = {name for name, field in operation.inputs.items() if field.required}
    if not required <= set(inputs) <= set(operation.inputs):
        raise OperationError(
            f"{operation.capability_id}: required inputs are {sorted(required)}, "
            f"optional are {sorted(set(operation.inputs) - required)}"
        )
    for name, value in inputs.items():
        field = operation.inputs[name]
        if type(value) is not _TYPES[field.type]:
            raise OperationError(f"{operation.capability_id}: {name} must be {field.type}")


def run_operation(operation: Operation, inputs: dict, client: httpx.Client, user: str | None = None) -> dict:
    """Run one operation and return its outcome.

    ``client`` carries the application base URL and the caller's credentials; ``user`` is the
    identifier the application gave for them, for requests that address the user's own record.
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
        params = {name: str(_value_of(value, inputs, responses, user)) for name, value in step.path_params.items()}
        if any(not _SEGMENT.fullmatch(value) for value in params.values()):
            raise OperationError(f"{step.id}: route argument must be a single path segment")
        path = _PLACEHOLDER.sub(lambda match: quote(params[match[1]], safe=""), step.path)
        body = None
        if step.body is not None:
            body = {key: _value_of(value, inputs, responses, user) for key, value in step.body.items()}
            body = {key: value for key, value in body.items() if value is not _OMITTED}
        query = {key: _value_of(value, inputs, responses, user) for key, value in (step.query or {}).items()}
        query = {
            key: str(value).lower() if isinstance(value, bool) else value
            for key, value in query.items() if value is not _OMITTED
        }
        reply = client.request(step.method, path, params=query or None, json=body, headers=AGENT_HEADERS)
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
