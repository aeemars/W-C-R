"""Configuration loading and validation for Workspace Change Radar."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

WORKSPACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CONFIG_ENV_VAR = "WCR_CONFIG"
DEPRECATED_LEARNING_ENV_VAR = "WCR_ENABLE_DEPRECATED_LEARNING"


class ConfigurationError(ValueError):
    """Raised when server or workspace configuration is missing or invalid."""


class UnknownWorkspaceError(KeyError):
    """Raised when a tool references a workspace ID that is not configured."""


class ScanLimits(BaseModel):
    """Bounded operational limits for repository scanning and output size."""

    max_files: int = Field(default=2000, ge=1, le=50_000)
    max_file_bytes: int = Field(default=512 * 1024, ge=256, le=10 * 1024 * 1024)
    max_results: int = Field(default=100, ge=1, le=1000)
    max_excerpt_chars: int = Field(default=200, ge=20, le=1000)
    max_scan_seconds: float = Field(default=10.0, gt=0.0, le=120.0)
    max_depth: int = Field(default=20, ge=1, le=100)
    cache_max_entries: int = Field(default=4, ge=0, le=64)
    cache_ttl_seconds: float = Field(default=30.0, ge=0.0, le=3600.0)


@dataclass(frozen=True, slots=True)
class WorkspaceConfig:
    """Operator-authorized workspace entry."""

    id: str
    name: str
    root_path: Path

    @classmethod
    def from_raw(cls, raw: dict[str, Any], *, base_dir: Path) -> WorkspaceConfig:
        """Validate and construct a WorkspaceConfig from a parsed TOML table."""
        raw_id = raw.get("id")
        if not isinstance(raw_id, str) or not WORKSPACE_ID_PATTERN.match(raw_id):
            raise ConfigurationError(
                "Workspace 'id' must be 1-64 characters matching [A-Za-z0-9._-] "
                "and starting with an alphanumeric character."
            )

        raw_path = raw.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ConfigurationError(f"Workspace '{raw_id}' is missing a non-empty 'path'.")
        if "\x00" in raw_path:
            raise ConfigurationError(f"Workspace '{raw_id}' path contains a null byte.")

        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = (base_dir / candidate).resolve()
        else:
            candidate = candidate.resolve()

        if not candidate.exists():
            raise ConfigurationError(f"Workspace '{raw_id}' path does not exist.")
        if not candidate.is_dir():
            raise ConfigurationError(f"Workspace '{raw_id}' path must be a directory.")

        raw_name = raw.get("name")
        if raw_name is not None and (not isinstance(raw_name, str) or not raw_name.strip()):
            raise ConfigurationError(f"Workspace '{raw_id}' 'name' must be a non-empty string.")

        name = raw_name.strip() if isinstance(raw_name, str) else raw_id
        return cls(id=raw_id, name=name, root_path=candidate)


@dataclass(frozen=True, slots=True)
class ServerConfig:
    """Top-level validated configuration for Workspace Change Radar."""

    workspaces: dict[str, WorkspaceConfig] = field(default_factory=dict)
    limits: ScanLimits = field(default_factory=ScanLimits)
    enable_deprecated_learning_tools: bool = False

    def get_workspace(self, workspace_id: str) -> WorkspaceConfig:
        """Look up a configured workspace by ID, rejecting unknown IDs."""
        if not isinstance(workspace_id, str) or workspace_id not in self.workspaces:
            available = ", ".join(sorted(self.workspaces.keys())) or "<none>"
            raise UnknownWorkspaceError(
                f"Unknown workspace_id '{workspace_id}'. Configured workspaces: {available}."
            )
        return self.workspaces[workspace_id]


class _RawConfigModel(BaseModel):
    """Internal Pydantic model to validate top-level TOML keys."""

    limits: ScanLimits = Field(default_factory=ScanLimits)
    enable_deprecated_learning_tools: bool = False

    @field_validator("enable_deprecated_learning_tools", mode="before")
    @classmethod
    def _coerce_bool(cls, value: Any) -> bool:
        if isinstance(value, bool):
            return value
        raise ValueError("enable_deprecated_learning_tools must be a boolean")


def _parse_bool_env(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ConfigurationError(f"Environment variable {name} must be a boolean value, got {raw!r}.")


def load_config(config_path: Path | str | None = None) -> ServerConfig:
    """Load and validate ServerConfig from an explicit path or WCR_CONFIG.

    Never falls back to the current working directory or home directory.
    """
    if config_path is None:
        env_value = os.environ.get(CONFIG_ENV_VAR, "").strip()
        if not env_value:
            raise ConfigurationError(
                f"No configuration file provided. Set {CONFIG_ENV_VAR} to a valid TOML "
                "configuration file defining [[workspaces]]."
            )
        resolved_path = Path(env_value).expanduser().resolve()
    else:
        resolved_path = Path(config_path).expanduser().resolve()

    if not resolved_path.is_file():
        raise ConfigurationError(f"Configuration file not found: {resolved_path.name}")

    try:
        raw_bytes = resolved_path.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigurationError(f"Failed to parse TOML configuration: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigurationError("Configuration root must be a TOML table.")

    server_section = data.get("server", {})
    if not isinstance(server_section, dict):
        raise ConfigurationError("[server] section must be a TOML table.")

    limits_section = data.get("limits", {})
    if not isinstance(limits_section, dict):
        raise ConfigurationError("[limits] section must be a TOML table.")

    try:
        parsed_meta = _RawConfigModel(
            limits=ScanLimits(**limits_section),
            enable_deprecated_learning_tools=server_section.get(
                "enable_deprecated_learning_tools", False
            ),
        )
    except Exception as exc:
        raise ConfigurationError(f"Invalid server/limits configuration: {exc}") from exc

    env_learning = _parse_bool_env(DEPRECATED_LEARNING_ENV_VAR)
    enable_learning = (
        env_learning if env_learning is not None else parsed_meta.enable_deprecated_learning_tools
    )

    raw_workspaces = data.get("workspaces")
    if not isinstance(raw_workspaces, list) or not raw_workspaces:
        raise ConfigurationError("Configuration must define at least one [[workspaces]] entry.")

    workspaces: dict[str, WorkspaceConfig] = {}
    base_dir = resolved_path.parent
    for idx, entry in enumerate(raw_workspaces):
        if not isinstance(entry, dict):
            raise ConfigurationError(f"[[workspaces]] entry #{idx + 1} must be a TOML table.")
        ws = WorkspaceConfig.from_raw(entry, base_dir=base_dir)
        if ws.id in workspaces:
            raise ConfigurationError(f"Duplicate workspace id '{ws.id}' in configuration.")
        workspaces[ws.id] = ws

    return ServerConfig(
        workspaces=workspaces,
        limits=parsed_meta.limits,
        enable_deprecated_learning_tools=enable_learning,
    )
