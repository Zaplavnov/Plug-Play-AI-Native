"""Configuration for a runtime serving several isolated applications."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

import yaml

from .config import ConfigError, Server


@dataclass(frozen=True)
class RegistryApplication:
    config: Path
    docs: Path
    source_base_url: str | None = None
    rag_id: str | None = None


@dataclass(frozen=True)
class Registry:
    applications: Mapping[str, RegistryApplication]
    storage_path: Path
    server: Server
    embedding_model: str = "text-embedding-3-small"
    workspace: Path | None = None


def load_registry(path: str | Path) -> Registry:
    """Load and validate a shared-runtime registry, resolving paths beside it."""
    path = Path(path).resolve()
    if not path.is_file():
        raise ConfigError(f"registry file not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ConfigError("registry must be a YAML mapping")
    entries = raw.get("applications")
    if not isinstance(entries, dict) or not entries:
        raise ConfigError("registry applications must be a non-empty mapping")
    applications: dict[str, RegistryApplication] = {}
    for app_id, item in entries.items():
        if not isinstance(app_id, str) or not app_id.strip() or app_id != app_id.strip():
            raise ConfigError("application IDs must be non-empty strings without surrounding whitespace")
        if not isinstance(item, dict):
            raise ConfigError(f"application {app_id!r} must be a YAML mapping")
        config_value, docs_value = item.get("config"), item.get("docs")
        if not all(isinstance(value, str) and value for value in (config_value, docs_value)):
            raise ConfigError(f"application {app_id!r} needs config and docs strings")
        config_path = (path.parent / config_value).resolve()
        docs_path = (path.parent / docs_value).resolve()
        # Registry loading is also used to index configuration before chat models
        # are configured. Full config/package validation happens at server startup.
        if not config_path.is_file():
            raise ConfigError(f"configuration file not found for {app_id!r}: {config_path}")
        if not docs_path.is_dir():
            raise ConfigError(f"docs directory not found for {app_id!r}: {docs_path}")
        source_base_url = item.get("source_base_url")
        if source_base_url is not None and (not isinstance(source_base_url, str) or not source_base_url):
            raise ConfigError(f"application {app_id!r} source_base_url must be a non-empty string")
        applications[app_id] = RegistryApplication(config_path, docs_path, source_base_url)
    storage_value = raw.get("storage_path")
    if not isinstance(storage_value, str) or not storage_value:
        raise ConfigError("registry needs a storage_path")
    storage_path = (path.parent / storage_value).resolve()
    server_raw = raw.get("server", {})
    if not isinstance(server_raw, dict):
        raise ConfigError("registry server must be a YAML mapping")
    try:
        server = Server.model_validate(server_raw)
    except Exception as exc:
        raise ConfigError(f"invalid registry server: {exc}") from exc
    embedding_model = raw.get("embedding_model", "text-embedding-3-small")
    if not isinstance(embedding_model, str) or not embedding_model.strip():
        raise ConfigError("embedding_model must be a non-empty string")
    return Registry(applications, storage_path, server, embedding_model)


def workspace_application(workspace: Path, app_id: str) -> RegistryApplication:
    """Read the atomic registration of a project without restarting the runtime."""
    if not re.fullmatch(r"[0-9a-f]{12}", app_id):
        raise KeyError(app_id)
    active_demo = workspace / "demos" / app_id / "active.json"
    if active_demo.is_file():
        marker = json.loads(active_demo.read_text(encoding="utf-8"))
        if marker.get("status") != "running" or marker.get("app_id") != app_id:
            raise ConfigError("demo application is not active")
        config = Path(marker.get("config", "")).resolve()
        docs = Path(marker.get("docs", "")).resolve()
        if not config.is_relative_to(workspace.resolve()) or not docs.is_relative_to(workspace.resolve()):
            raise ConfigError("demo registration paths must stay inside workspace")
        if not config.is_file():
            raise ConfigError("demo configuration is missing")
        return RegistryApplication(config, docs, rag_id=f"{app_id}:demo")
    root = workspace / app_id
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    registration = state.get("runtime_registration")
    if not registration or registration.get("status") != "ready":
        raise ConfigError("application is not ready")
    revision = registration["revision"]
    if not re.fullmatch(r"[0-9a-f]{64}", revision):
        raise ConfigError("invalid application revision")
    release = root / "releases" / revision
    return RegistryApplication(release / "pnp.yaml", root / "docs", rag_id=f"{app_id}:{revision}")
