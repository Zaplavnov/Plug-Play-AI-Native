"""Turn integration package operations into tools an agent can call."""

import json
import re
from collections.abc import Callable

import httpx
from langchain_core.tools import BaseTool, StructuredTool

from .executor import AGENT_HEADERS, OperationError, error_code, run_operation
from .package import Operation, Package

MAX_RESULT_CHARS = 20_000
# Fields of an application response the model must never see, whatever the API returns.
SECRET_FIELD = re.compile(r"pass(word|wd)?$|secret|token|api_?key|hash$", re.IGNORECASE)


def redact(value):
    """Drop credentials an API response may carry (password hashes, tokens) at any depth."""
    if isinstance(value, dict):
        return {key: redact(item) for key, item in value.items() if not SECRET_FIELD.search(key)}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def describe(operation: Operation) -> str:
    text = operation.title
    if operation.limitations:
        text += "\nОграничения: " + " ".join(operation.limitations)
    return text


def _make_tool(
    operation: Operation, client: httpx.Client, audit: Callable[[dict], None] | None, user: str | None
) -> BaseTool:
    def call(**inputs) -> str:
        inputs = {name: value for name, value in inputs.items() if value is not None}  # null means "not given"
        try:
            outcome = run_operation(operation, inputs, client, user)
        except OperationError as error:
            outcome = {"status": "rejected", "error": "INVALID_ARGUMENT", "message": str(error)}
        except httpx.HTTPError as error:
            outcome = {"status": "network_error", "error": "TEMPORARY_FAILURE", "message": str(error)}
        trace = outcome.pop("trace", [])
        if audit:
            audit({
                "operation": operation.capability_id,
                "inputs": inputs,
                "status": outcome["status"],
                "error": outcome.get("error"),
                "requests": [f"{item['method']} {item['path']} -> {item['http_status']}" for item in trace],
            })
        if any(item["method"] != "GET" and item["http_status"] < 400 for item in trace):
            # The application accepted a change, even if a later step failed. The widget reads
            # this mark and tells the application to refresh what it shows.
            outcome = {"changed": True, **outcome}
        text = json.dumps(redact(outcome), ensure_ascii=False)
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + "… [результат обрезан]"
        return text

    return StructuredTool.from_function(
        func=call,
        name=operation.capability_id,
        description=describe(operation),
        args_schema=operation.input_schema,
    )


CURRENT_USER = "current_user"


def current_user_tool(request: str, client: httpx.Client) -> BaseTool:
    """Who the assistant acts for: the application's own answer to the user's credentials."""
    path = request.split(" ", 1)[1]

    def call() -> str:
        try:
            reply = client.get(path, headers=AGENT_HEADERS)
        except httpx.HTTPError as error:
            return json.dumps({"status": "network_error", "error": "TEMPORARY_FAILURE", "message": str(error)})
        if reply.status_code >= 400:
            return json.dumps({"status": "http_error", "error": error_code(reply.status_code)})
        try:
            data = reply.json()
        except ValueError:
            data = None
        return json.dumps({"status": "ok", "result": redact(data)}, ensure_ascii=False)[:MAX_RESULT_CHARS]

    return StructuredTool.from_function(
        func=call,
        name=CURRENT_USER,
        description="Кто сейчас работает с приложением: данные текущего пользователя (идентификатор, имя, логин). "
                    "Вызывай, когда действию нужен идентификатор или логин самого пользователя.",
    )


class SignedIn(str):
    """The identifier of the signed-in user, with the application's whole answer about them."""

    profile: object = None


def signed_in_user(identity, client: httpx.Client) -> SignedIn | None:
    """Ask the application who the forwarded credentials belong to."""
    reply = client.get(identity.request.split(" ", 1)[1], headers=AGENT_HEADERS)
    if reply.status_code >= 400:
        return None
    value = profile = reply.json()
    try:
        for part in identity.field.split("."):
            value = value[part]
    except (KeyError, TypeError):
        return None
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    user = SignedIn(value)
    user.profile = profile
    return user


def build_tools(
    package: Package, client: httpx.Client, audit: Callable[[dict], None] | None = None, user: str | None = None
) -> list[BaseTool]:
    """One tool per operation; the model sees only name, description and inputSchema.

    ``audit`` receives a record of every operation that was actually run; ``user`` is the
    identifier of the signed-in user for operations on the user's own record.
    """
    return [_make_tool(operation, client, audit, user) for operation in package.operations]
