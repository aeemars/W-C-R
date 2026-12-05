from __future__ import annotations

import os
from pathlib import Path

import pytest

from workspace_change_radar.config import (
    CONFIG_ENV_VAR,
    ConfigurationError,
    ScanLimits,
    UnknownWorkspaceError,
    WorkspaceConfig,
    load_config,
)
from workspace_change_radar.scanner import scan_workspace
from workspace_change_radar.security import (
    PathValidationError,
    redact_secrets,
    validate_workspace_path,
)


def test_load_config_valid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo_a"
    repo.mkdir()
    cfg_file = tmp_path / "workspaces.toml"
    cfg_file.write_text(
        f"""
[server]
enable_deprecated_learning_tools = false

[limits]
max_files = 50
max_results = 20

[[workspaces]]
id = "repo-a"
name = "Repo A"
path = "{repo.as_posix()}"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv(CONFIG_ENV_VAR, str(cfg_file))

    cfg = load_config()
    assert "repo-a" in cfg.workspaces
    assert cfg.workspaces["repo-a"].name == "Repo A"
    assert cfg.workspaces["repo-a"].root_path == repo.resolve()
    assert cfg.limits.max_files == 50
    assert cfg.limits.max_results == 20
    assert cfg.enable_deprecated_learning_tools is False


def test_load_config_missing_env_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONFIG_ENV_VAR, raising=False)
    with pytest.raises(ConfigurationError, match="No configuration file provided"):
        load_config()


@pytest.mark.parametrize(
    ("toml_body", "err_match"),
    [
        ("not = [valid", "Failed to parse TOML"),
        (
            "[server]\nenable_deprecated_learning_tools = false\n",
            "at least one \\[\\[workspaces\\]\\]",
        ),
        (
            '[[workspaces]]\nid = "bad id!"\npath = "/tmp"\n',
            "Workspace 'id' must be 1-64 characters",
        ),
        (
            '[[workspaces]]\nid = "dup"\npath = "."\n[[workspaces]]\nid = "dup"\npath = "."\n',
            "Duplicate workspace id",
        ),
        (
            '[[workspaces]]\nid = "missing"\npath = "./does_not_exist"\n',
            "does not exist",
        ),
        (
            '[limits]\nmax_files = 0\n[[workspaces]]\nid = "ok"\npath = "."\n',
            "Invalid server/limits configuration",
        ),
    ],
)
def test_load_config_invalid_cases(tmp_path: Path, toml_body: str, err_match: str) -> None:
    cfg_file = tmp_path / "bad.toml"
    cfg_file.write_text(toml_body, encoding="utf-8")
    with pytest.raises(ConfigurationError, match=err_match):
        load_config(cfg_file)


def test_unknown_workspace_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg_file = tmp_path / "ws.toml"
    cfg_file.write_text(
        f'[[workspaces]]\nid = "known"\npath = "{repo.as_posix()}"\n',
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    with pytest.raises(UnknownWorkspaceError, match="Unknown workspace_id 'unknown'"):
        cfg.get_workspace("unknown")


def test_path_validation_blocks_traversal_absolute_and_symlinks(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "pkg").mkdir()
    (ws / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")

    outside = tmp_path / "outside_secret.py"
    outside.write_text("SECRET = '12345'\n", encoding="utf-8")

    # Valid relative path
    ok = validate_workspace_path(ws, "pkg/mod.py", must_exist=True)
    assert ok.relative_posix == "pkg/mod.py"

    # Absolute path rejected
    with pytest.raises(PathValidationError, match="Absolute paths"):
        validate_workspace_path(ws, "/etc/passwd")

    # Traversal rejected
    with pytest.raises(PathValidationError, match="Path traversal"):
        validate_workspace_path(ws, "../outside_secret.py")

    with pytest.raises(PathValidationError, match="Path traversal"):
        validate_workspace_path(ws, "pkg/../../outside_secret.py")

    # Null byte rejected
    with pytest.raises(PathValidationError, match="null byte"):
        validate_workspace_path(ws, "pkg/mod.py\x00.txt")

    # Symlink escape rejected
    escape_link = ws / "pkg" / "escape.py"
    os.symlink(outside, escape_link)
    with pytest.raises(PathValidationError, match="escapes configured workspace root"):
        validate_workspace_path(ws, "pkg/escape.py")


def test_scanner_respects_gitignore_skips_secrets_and_symlink_escapes(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / ".gitignore").write_text("ignored_mod.py\nbuild_custom/\n", encoding="utf-8")
    (ws / "good.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    (ws / "ignored_mod.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "build_custom").mkdir()
    (ws / "build_custom" / "gen.py").write_text("x = 2\n", encoding="utf-8")
    (ws / ".venv" / "lib").mkdir(parents=True)
    (ws / ".venv" / "lib" / "dep.py").write_text("x = 3\n", encoding="utf-8")
    (ws / ".env").write_text("API_KEY=supersecret\n", encoding="utf-8")
    (ws / "credentials.json").write_text('{"token": "abc"}\n', encoding="utf-8")

    outside = tmp_path / "outside.py"
    outside.write_text("z = 9\n", encoding="utf-8")
    os.symlink(outside, ws / "evil_link.py")

    workspace = WorkspaceConfig(id="ws", name="WS", root_path=ws.resolve())
    scan = scan_workspace(workspace, ScanLimits())

    rel_paths = [f.rel_path for f in scan.python_files]
    assert rel_paths == ["good.py"]
    assert any("evil_link.py" in w for w in scan.warnings)


def test_redact_secrets() -> None:
    sample = "token='my_secret_value_123' Bearer abcdef1234567890 AKIA1234567890ABCDEF"
    redacted = redact_secrets(sample)
    assert "my_secret_value_123" not in redacted
    assert "abcdef1234567890" not in redacted
    assert "AKIA1234567890ABCDEF" not in redacted
