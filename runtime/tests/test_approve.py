import json

import pytest
import yaml

from pnp_runtime.approve import Approval, ApprovalError, approved_catalog, approved_package, canonical_hash, draft_approval
from pnp_runtime.config import ConfigError, load_config, load_approved_package
from pnp_runtime.package import Package
from conftest import FIXTURE

CATALOG = json.loads((FIXTURE.parent / "tasktracker-catalog.json").read_text(encoding="utf-8"))


def approval(edit=lambda capabilities: None, **options):
    draft = draft_approval(CATALOG, **options)
    edit(draft["capabilities"])
    return Approval.model_validate(draft)


def test_draft_approves_nothing_and_confirms_everything_but_reads():
    capabilities = draft_approval(CATALOG)["capabilities"]
    assert not any(entry["approved"] for entry in capabilities.values())
    assert capabilities["show_project_board"]["confirmation"] == "none"
    assert capabilities["complete_task_if_subtasks_done"]["confirmation"] == "required"
    assert capabilities["show_project_board"]["requests"] == ["GET /api/projects/:id/board"]


def test_only_approved_capabilities_reach_tool_generation():
    result = approved_catalog(CATALOG, approval(lambda c: c["show_project_board"].update(approved=True)))
    assert [item["id"] for item in result["capabilities"]] == ["show_project_board"]
    assert result["commit"] == CATALOG["commit"]


def test_approval_must_match_the_catalog_and_approve_something():
    with pytest.raises(ApprovalError, match="no capability"):
        approved_catalog(CATALOG, approval())
    changed = {**CATALOG, "coverage_notes": ["changed"]}
    with pytest.raises(ApprovalError, match="changed"):
        approved_catalog(changed, approval(approve_all=True))
    partial = draft_approval(CATALOG, approve_all=True)
    partial["capabilities"].pop("show_project_board")
    with pytest.raises(ApprovalError, match="every capability"):
        approved_catalog(CATALOG, Approval.model_validate(partial))


def test_package_gets_the_approved_policy():
    decided = approval(lambda c: c["complete_task_if_subtasks_done"].update(confirmation="none"), approve_all=True)
    package = approved_package(Package.model_validate_json(FIXTURE.read_bytes()), CATALOG, decided)
    by_id = {op.capability_id: op for op in package.operations}
    assert not by_id["complete_task_if_subtasks_done"].needs_confirmation
    assert by_id["set_two_hour_estimate_and_add_ai_tag"].needs_confirmation
    assert not any(op.review_required for op in package.operations)


def test_package_generated_from_more_than_was_approved_is_refused():
    narrowed = approval(lambda c: c["show_project_board"].update(approved=True))
    with pytest.raises(ApprovalError, match="approved part"):
        approved_package(Package.model_validate_json(FIXTURE.read_bytes()), CATALOG, narrowed)


def test_fixture_package_was_generated_from_the_fixture_catalog():
    assert Package.model_validate_json(FIXTURE.read_bytes()).source.catalog_sha256 == canonical_hash(CATALOG)


def write_config(tmp_path, package_path, **extra):
    config = {"application": {"name": "App", "base_url": "http://app.test"},
              "package": str(package_path), "model": {"name": "m"}, **extra}
    path = tmp_path / "pnp.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return path


def test_runtime_refuses_unapproved_package(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    with pytest.raises(ConfigError, match="not been approved"):
        load_approved_package(load_config(write_config(tmp_path, FIXTURE)))
    allowed = load_config(write_config(tmp_path, FIXTURE, allow_unapproved=True))
    assert len(load_approved_package(allowed).operations) == 3


def test_runtime_loads_approved_package_relative_to_config(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "from-env")
    package = approved_package(Package.model_validate_json(FIXTURE.read_bytes()), CATALOG, approval(approve_all=True))
    (tmp_path / "approved.json").write_text(package.model_dump_json(by_alias=True), encoding="utf-8")
    config = load_config(write_config(tmp_path, "approved.json"))
    assert config.model.name == "from-env"
    assert len(load_approved_package(config).operations) == 3
