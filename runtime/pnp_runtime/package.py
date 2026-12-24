"""Integration package contract consumed by the runtime.

The models mirror ``integration/manifest.py`` of the integration workflow
(``schema_version: 1``). The only addition is the optional ``confirmation``
field of an operation; packages without it stay valid.
"""

import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Name = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]*$")]
Route = Annotated[
    str,
    Field(pattern=r"^/(?:[A-Za-z0-9_.-]+|:[A-Za-z][A-Za-z0-9_]*)(?:/(?:[A-Za-z0-9_.-]+|:[A-Za-z][A-Za-z0-9_]*))*/?$"),
]
Method = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]


class Input(Record):
    type: Literal["integer", "string", "boolean"]
    description: str = Field(min_length=1)
    # An optional input may be omitted; request fields that take their value from it are then not sent.
    required: bool = True


class InputValue(Record):
    kind: Literal["input"]
    name: Name


class Constant(Record):
    kind: Literal["constant"]
    # null clears a field.
    value: str | int | bool | list[str] | None


class CurrentUser(Record):
    """The identifier of the user the assistant acts for, as the application itself reports it."""
    kind: Literal["current_user"]
    # A dotted path in the application's answer about the signed-in user, such as "user.username";
    # absent for the identifier itself.
    field: str | None = None


class ResponseField(Record):
    kind: Literal["response_field"]
    step: Name
    field: Name


class AppendUnique(Record):
    kind: Literal["append_unique"]
    source: ResponseField
    item: InputValue | Constant


Simple = Annotated[InputValue | Constant | CurrentUser, Field(discriminator="kind")]
Value = Annotated[InputValue | Constant | CurrentUser | ResponseField | AppendUnique, Field(discriminator="kind")]


class AllTrue(Record):
    source: ResponseField
    field: Name


class Step(Record):
    id: Name
    method: Method
    path: Route
    path_params: dict[Name, Simple]
    # Query-string parameters; absent in packages that do not use them.
    query: dict[Name, Simple] | None = None
    body: dict[Name, Value] | None
    only_if_all_true: AllTrue | None

    @model_validator(mode="after")
    def check_request(self):
        placeholders = set(re.findall(r":([A-Za-z][A-Za-z0-9_]*)", self.path))
        if set(self.path_params) != placeholders:
            raise ValueError(f"{self.id}: route parameters must match placeholders")
        if self.method in {"GET", "DELETE"} and self.body is not None:
            raise ValueError(f"{self.id}: {self.method} cannot have a body in v1")
        return self


class Citation(Record):
    path: str = Field(min_length=1)
    start: int = Field(ge=1)
    end: int = Field(ge=1)
    excerpt: str = Field(min_length=1)


class Operation(Record):
    capability_id: Name
    title: str
    inputs: dict[Name, Input]
    input_schema: dict = Field(alias="inputSchema")
    steps: list[Step] = Field(min_length=1, max_length=6)
    review_required: bool
    limitations: list[str]
    evidence: list[Citation] = Field(min_length=1)
    # Set by the approval stage. When absent the runtime asks for confirmation
    # before any operation that is not read-only.
    confirmation: Literal["required", "none"] | None = None

    @model_validator(mode="after")
    def check_references(self):
        prior = set()
        for step in self.steps:
            if step.id in prior:
                raise ValueError(f"duplicate step {step.id}")
            for value in step.path_params.values():
                if isinstance(value, InputValue) and value.name in self.inputs and not self.inputs[value.name].required:
                    raise ValueError(f"{step.id}: a route parameter needs a required input")
            for value in [*step.path_params.values(), *(step.query or {}).values(), *(step.body or {}).values()]:
                inputs = [value] if isinstance(value, InputValue) else []
                results = [value] if isinstance(value, ResponseField) else []
                if isinstance(value, AppendUnique):
                    results.append(value.source)
                    if isinstance(value.item, InputValue):
                        inputs.append(value.item)
                if any(ref.name not in self.inputs for ref in inputs):
                    raise ValueError(f"{step.id}: input must be declared")
                if any(ref.step not in prior for ref in results):
                    raise ValueError(f"{step.id}: reference must target an earlier step")
            if step.only_if_all_true and step.only_if_all_true.source.step not in prior:
                raise ValueError(f"{step.id}: guard must read an earlier step")
            prior.add(step.id)
        expected = {
            "type": "object",
            "properties": {name: field.model_dump(exclude={"required"}) for name, field in self.inputs.items()},
            "required": [name for name, field in self.inputs.items() if field.required],
            "additionalProperties": False,
        }
        if self.input_schema != expected:
            raise ValueError(f"{self.capability_id}: inputSchema differs from inputs")
        return self

    @property
    def read_only(self) -> bool:
        return all(step.method == "GET" for step in self.steps)

    @property
    def needs_confirmation(self) -> bool:
        if self.confirmation is not None:
            return self.confirmation == "required"
        return not self.read_only


class Source(Record):
    commit: Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
    catalog_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Package(Record):
    schema_version: Literal[1]
    kind: Literal["integration_package"]
    source: Source
    compiler_model: str
    operations: list[Operation] = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def unique_operations(self):
        ids = [op.capability_id for op in self.operations]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate capability_id")
        return self


def load_package(path: str | Path) -> Package:
    return Package.model_validate_json(Path(path).read_bytes())
