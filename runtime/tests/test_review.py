import pytest
import yaml

from pnp_runtime.config import ConfigError, load_config, load_reviewed_package
from pnp_runtime.review import Review, ReviewError, apply_review, draft_review
from conftest import FIXTURE


def reviewed(edit):
    payload = FIXTURE.read_bytes()
    draft = draft_review(payload)
    edit(draft["operations"])
    return apply_review(payload, Review.model_validate(draft))


def test_draft_enables_nothing_and_confirms_writes():
    operations = draft_review(FIXTURE.read_bytes())["operations"]
    assert not any(entry["enabled"] for entry in operations.values())
    assert operations["show_project_board"]["confirmation"] == "none"
    assert operations["complete_task_if_subtasks_done"]["confirmation"] == "required"


def test_apply_keeps_enabled_operations_with_their_policy():
    def edit(operations):
        operations["show_project_board"]["enabled"] = True
        operations["complete_task_if_subtasks_done"].update(enabled=True, confirmation="none")

    package = reviewed(edit)
    by_id = {op.capability_id: op for op in package.operations}
    assert set(by_id) == {"show_project_board", "complete_task_if_subtasks_done"}
    assert not by_id["complete_task_if_subtasks_done"].needs_confirmation
    assert not any(op.review_required for op in package.operations)


def test_apply_rejects_nothing_enabled_changed_package_and_missing_decisions():
    payload = FIXTURE.read_bytes()
    with pytest.raises(ReviewError):
        reviewed(lambda operations: None)
    stale = draft_review(payload, approve_all=True)
    with pytest.raises(ReviewError):
        apply_review(payload + b"\n", Review.model_validate(stale))
    partial = draft_review(payload, approve_all=True)
    partial["operations"].pop("show_project_board")
    with pytest.raises(ReviewError):
        apply_review(payload, Review.model_validate(partial))


def write_config(tmp_path, package_path, **extra):
    config = {"application": {"name": "App", "base_url": "http://app.test"},
              "package": str(package_path), "model": {"name": "m"}, **extra}
    path = tmp_path / "pnp.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return path


def test_runtime_refuses_unreviewed_package(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    with pytest.raises(ConfigError, match="not been reviewed"):
        load_reviewed_package(load_config(write_config(tmp_path, FIXTURE)))
    allowed = load_config(write_config(tmp_path, FIXTURE, allow_unreviewed=True))
    assert len(load_reviewed_package(allowed).operations) == 3


def test_runtime_loads_reviewed_package_relative_to_config(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "from-env")
    package = reviewed(lambda operations: operations["show_project_board"].update(enabled=True))
    (tmp_path / "reviewed.json").write_text(package.model_dump_json(by_alias=True), encoding="utf-8")
    config = load_config(write_config(tmp_path, "reviewed.json"))
    assert config.model.name == "from-env"
    assert [op.capability_id for op in load_reviewed_package(config).operations] == ["show_project_board"]
