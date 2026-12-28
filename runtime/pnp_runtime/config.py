"""Runtime configuration: one YAML file per connected application.

Secrets stay out of the file: the model API key comes from ``OPENAI_API_KEY``.
"""

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from .package import Package, load_package


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Identity(Section):
    """How to learn who the current user is: a request sent with the user's own credentials."""

    request: str = Field(pattern=r"^GET /\S*$")
    # Field of the JSON response that identifies the user, e.g. ``id`` or ``user.id``.
    field: str


class Application(Section):
    name: str
    description: str = ""
    # Where the runtime reaches the application API.
    base_url: str
    # Without it conversations are not bound to a user: fine only for an application without accounts.
    identity: Identity | None = None


class Model(Section):
    # OPENAI_MODEL and OPENAI_BASE_URL override these values.
    name: str | None = None
    base_url: str | None = None


class Server(Section):
    host: str = "127.0.0.1"
    port: int = 8717


class Storage(Section):
    # SQLite file with conversations, relative to the configuration file; in memory when not set.
    path: Path | None = None


class Audit(Section):
    # JSON Lines file with every operation the assistant ran; relative to the configuration file.
    path: Path | None = None


class Trace(Section):
    # JSON Lines file with every model and tool call; relative to the configuration file.
    path: Path | None = None
    # Also record message and tool texts. They may hold the user's data: keep off in production.
    content: bool = False


class Rag(Section):
    index_path: Path
    docs_path: Path
    embedding_model: str = "text-embedding-3-small"


class Limits(Section):
    model_calls: int = Field(default=12, ge=1)
    tool_calls: int = Field(default=20, ge=1)


class Config(Section):
    application: Application
    # Path to the approved integration package, relative to this file.
    package: Path
    model: Model = Model()
    server: Server = Server()
    limits: Limits = Limits()
    storage: Storage = Storage()
    audit: Audit = Audit()
    trace: Trace = Trace()
    rag: Rag | None = None
    # Development only: run a package that has not passed pnp-approve.
    allow_unapproved: bool = False


class ConfigError(ValueError):
    """The configuration cannot be used to start the runtime."""


def load_config(path: str | Path | None = None, *, prefer_file_model: bool = False) -> Config:
    path = Path(path or os.environ.get("PNP_CONFIG") or "pnp.yaml")
    if not path.is_file():
        raise ConfigError(f"configuration file not found: {path}")
    config = Config.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    config.package = (path.parent / config.package).resolve()
    if config.storage.path:
        config.storage.path = (path.parent / config.storage.path).resolve()
    if config.audit.path:
        config.audit.path = (path.parent / config.audit.path).resolve()
    if config.trace.path:
        config.trace.path = (path.parent / config.trace.path).resolve()
    if config.rag:
        config.rag.index_path = (path.parent / config.rag.index_path).resolve()
        config.rag.docs_path = (path.parent / config.rag.docs_path).resolve()
    for field, variable in (("name", "OPENAI_MODEL"), ("base_url", "OPENAI_BASE_URL")):
        configured = getattr(config.model, field)
        if not (prefer_file_model and configured):
            setattr(config.model, field, os.environ.get(variable) or configured)
    if not config.model.name:
        raise ConfigError("set model.name in the configuration or OPENAI_MODEL")
    return config


def load_approved_package(config: Config) -> Package:
    package = load_package(config.package)
    pending = [op.capability_id for op in package.operations if op.review_required]
    if pending and not config.allow_unapproved:
        raise ConfigError(
            f"operations have not been approved: {', '.join(pending)}. "
            "Build the approved package with pnp-approve (see README)."
        )
    return package
