"""Turn integration package operations into tools an agent can call."""

import json

import httpx
from langchain_core.tools import BaseTool, StructuredTool

from .executor import OperationError, run_operation
from .package import Operation, Package

MAX_RESULT_CHARS = 20_000


def describe(operation: Operation) -> str:
    text = operation.title
    if operation.limitations:
        text += "\nОграничения: " + " ".join(operation.limitations)
    return text


def _make_tool(operation: Operation, client: httpx.Client) -> BaseTool:
    def call(**inputs) -> str:
        try:
            outcome = run_operation(operation, inputs, client)
        except OperationError as error:
            outcome = {"status": "rejected", "error": "INVALID_ARGUMENT", "message": str(error)}
        except httpx.HTTPError as error:
            outcome = {"status": "network_error", "error": "TEMPORARY_FAILURE", "message": str(error)}
        outcome.pop("trace", None)
        text = json.dumps(outcome, ensure_ascii=False)
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + "… [результат обрезан]"
        return text

    return StructuredTool.from_function(
        func=call,
        name=operation.capability_id,
        description=describe(operation),
        args_schema=operation.input_schema,
    )


def build_tools(package: Package, client: httpx.Client) -> list[BaseTool]:
    """One tool per operation; the model sees only name, description and inputSchema."""
    return [_make_tool(operation, client) for operation in package.operations]
