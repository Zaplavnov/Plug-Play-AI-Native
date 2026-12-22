"""Approval: the workflow stage between discovery and tool generation.

Discovery proposes what the assistant could do in the application (a capability
catalog). The developer approves the capabilities the assistant may use and says
which of them need the user's confirmation. Tools are generated only for the
approved part, and the approved package is what the runtime runs.

    pnp-approve draft catalog.json -o approval.yaml          # then edit approval.yaml
    pnp-approve catalog catalog.json approval.yaml -o catalog.approved.json
    # ... generate the package from catalog.approved.json (integration/manifest.py) ...
    pnp-approve package package.json approval.yaml --catalog catalog.json -o package.approved.json
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from .package import Package


class Decision(BaseModel):
    # Informational fields of the draft (title, behavior, requests...) are ignored.
    model_config = ConfigDict(extra="ignore")

    approved: bool
    confirmation: Literal["required", "none"]


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")

    catalog_sha256: str
    capabilities: dict[str, Decision]


class ApprovalError(ValueError):
    """The approval does not match the catalog or the package."""


def canonical_hash(document: dict) -> str:
    """The catalog hash the integration workflow writes to ``source.catalog_sha256``."""
    encoded = json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def draft_approval(catalog: dict, *, approve_all: bool = False) -> dict:
    """An approval file for the developer to edit: nothing is approved until they say so."""
    return {
        "catalog_sha256": canonical_hash(catalog),
        "capabilities": {
            item["id"]: {
                "title": item["title"],
                **({"value": item["value"]} if item.get("value") else {}),
                "effect": item["effect"],
                "behavior": item["behavior"],
                "requests": [f"{binding['method']} {binding['path']}" for binding in item["bindings"]],
                "uncertainty": item["uncertainty"],
                "approved": approve_all,
                # Anything that is not a plain read asks the user unless the developer decides otherwise.
                "confirmation": "none" if item["effect"] == "read" else "required",
            }
            for item in catalog["capabilities"]
        },
    }


def approved_catalog(catalog: dict, approval: Approval) -> dict:
    """The part of the catalog tools may be generated for."""
    if canonical_hash(catalog) != approval.catalog_sha256:
        raise ApprovalError("the catalog has changed since the approval was drafted; draft it again")
    known = {item["id"] for item in catalog["capabilities"]}
    if known != set(approval.capabilities):
        raise ApprovalError(
            f"the approval must decide every capability of the catalog: {sorted(known ^ set(approval.capabilities))}"
        )
    kept = [item for item in catalog["capabilities"] if approval.capabilities[item["id"]].approved]
    if not kept:
        raise ApprovalError("no capability is approved")
    return {**catalog, "capabilities": kept}


def approved_package(package: Package, catalog: dict, approval: Approval) -> Package:
    """The package the runtime runs: generated from the approved catalog, with the approved policy."""
    expected = approved_catalog(catalog, approval)
    if package.source.catalog_sha256 != canonical_hash(expected):
        raise ApprovalError("the package was not generated from the approved part of this catalog")
    operations = []
    for operation in package.operations:
        decision = approval.capabilities.get(operation.capability_id)
        if decision is None or not decision.approved:
            raise ApprovalError(f"operation {operation.capability_id} is not an approved capability")
        operations.append(
            operation.model_copy(update={"confirmation": decision.confirmation, "review_required": False})
        )
    return package.model_copy(update={"operations": operations})


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    draft = commands.add_parser("draft", help="Write an approval file for a capability catalog.")
    draft.add_argument("catalog", type=Path)
    draft.add_argument("-o", "--output", type=Path)
    draft.add_argument("--approve-all", action="store_true", help="Approve every capability (for demos).")
    catalog = commands.add_parser("catalog", help="Write the approved part of the catalog.")
    catalog.add_argument("catalog", type=Path)
    catalog.add_argument("approval", type=Path)
    catalog.add_argument("-o", "--output", type=Path, required=True)
    package = commands.add_parser("package", help="Apply the approval to a generated package.")
    package.add_argument("package", type=Path)
    package.add_argument("approval", type=Path)
    package.add_argument("--catalog", type=Path, required=True, help="The full catalog the approval was drafted for.")
    package.add_argument("-o", "--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "draft":
            text = yaml.safe_dump(
                draft_approval(_read_json(args.catalog), approve_all=args.approve_all),
                allow_unicode=True, sort_keys=False, width=100,
            )
            if args.output:
                args.output.write_text(text, encoding="utf-8")
            else:
                sys.stdout.write(text)
            return 0
        approval = Approval.model_validate(yaml.safe_load(args.approval.read_text(encoding="utf-8")))
        if args.command == "catalog":
            result = approved_catalog(_read_json(args.catalog), approval)
            args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"Approved: {', '.join(item['id'] for item in result['capabilities'])}", file=sys.stderr)
        else:
            result = approved_package(
                Package.model_validate_json(args.package.read_bytes()), _read_json(args.catalog), approval
            )
            args.output.write_text(result.model_dump_json(by_alias=True, indent=2) + "\n", encoding="utf-8")
            print(f"Tools: {', '.join(op.capability_id for op in result.operations)}", file=sys.stderr)
    except (OSError, KeyError, ValueError, ValidationError, ApprovalError, yaml.YAMLError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
