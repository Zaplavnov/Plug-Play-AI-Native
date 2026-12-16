"""Developer review of an integration package.

The integration workflow only proposes operations. Here the developer decides
which of them the assistant may use and which need the user's confirmation:

    pnp-review draft package.json -o review.yaml     # then edit review.yaml
    pnp-review apply package.json review.yaml -o package.reviewed.json

The runtime accepts only the reviewed package.
"""

import argparse
import hashlib
import sys
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from .package import Operation, Package


class Decision(BaseModel):
    # Informational fields of the draft (title, requests, limitations) are ignored.
    model_config = ConfigDict(extra="ignore")

    enabled: bool
    confirmation: Literal["required", "none"]


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")

    package_sha256: str
    operations: dict[str, Decision]


class ReviewError(ValueError):
    """The review file does not match the package."""


def _default_confirmation(operation: Operation) -> str:
    return "none" if operation.read_only else "required"


def draft_review(payload: bytes, *, approve_all: bool = False) -> dict:
    """A review file for the developer to edit: nothing is enabled until they say so."""
    package = Package.model_validate_json(payload)
    return {
        "package_sha256": hashlib.sha256(payload).hexdigest(),
        "operations": {
            operation.capability_id: {
                "title": operation.title,
                "effect": "read" if operation.read_only else "write",
                "requests": [f"{step.method} {step.path}" for step in operation.steps],
                "limitations": operation.limitations,
                "enabled": approve_all,
                "confirmation": _default_confirmation(operation),
            }
            for operation in package.operations
        },
    }


def apply_review(payload: bytes, review: Review) -> Package:
    """The package the runtime runs: enabled operations with their confirmation rule."""
    if hashlib.sha256(payload).hexdigest() != review.package_sha256:
        raise ReviewError("the package has changed since the review was drafted; draft it again")
    package = Package.model_validate_json(payload)
    known = {operation.capability_id for operation in package.operations}
    if known != set(review.operations):
        differing = sorted(known ^ set(review.operations))
        raise ReviewError(f"the review must decide every operation of the package: {differing}")
    approved = [
        operation.model_copy(update={
            "confirmation": review.operations[operation.capability_id].confirmation,
            "review_required": False,
        })
        for operation in package.operations
        if review.operations[operation.capability_id].enabled
    ]
    if not approved:
        raise ReviewError("no operation is enabled")
    return package.model_copy(update={"operations": approved})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    draft = commands.add_parser("draft", help="Write a review file for a package.")
    draft.add_argument("package", type=Path)
    draft.add_argument("-o", "--output", type=Path)
    draft.add_argument("--approve-all", action="store_true", help="Enable every operation (for demos).")
    apply = commands.add_parser("apply", help="Build the reviewed package.")
    apply.add_argument("package", type=Path)
    apply.add_argument("review", type=Path)
    apply.add_argument("-o", "--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        payload = args.package.read_bytes()
        if args.command == "draft":
            text = yaml.safe_dump(
                draft_review(payload, approve_all=args.approve_all), allow_unicode=True, sort_keys=False, width=100
            )
            if args.output:
                args.output.write_text(text, encoding="utf-8")
            else:
                sys.stdout.write(text)
        else:
            review = Review.model_validate(yaml.safe_load(args.review.read_text(encoding="utf-8")))
            package = apply_review(payload, review)
            args.output.write_text(package.model_dump_json(by_alias=True, indent=2) + "\n", encoding="utf-8")
            print(f"Enabled: {', '.join(op.capability_id for op in package.operations)}", file=sys.stderr)
    except (OSError, ValidationError, ReviewError, yaml.YAMLError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
