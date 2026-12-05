"""Path validation, sensitive-file filtering, and secret redaction."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

SKIPPED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        ".env",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".eggs",
        "dist",
        "build",
        "htmlcov",
        "site-packages",
        ".hypothesis",
        ".idea",
        ".vscode",
    }
)

SENSITIVE_EXACT_NAMES: frozenset[str] = frozenset(
    {
        ".env",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".htpasswd",
        ".pgpass",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
    }
)

SENSITIVE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".jks",
        ".keystore",
        ".kdbx",
        ".der",
        ".crt",
        ".cer",
    }
)

BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pyc",
        ".pyo",
        ".so",
        ".pyd",
        ".dll",
        ".dylib",
        ".exe",
        ".bin",
        ".o",
        ".a",
        ".lib",
        ".whl",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".sqlite",
        ".sqlite3",
        ".db",
    }
)

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

# Secret patterns for optional, opt-in redaction in the deprecated sampling exercise.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{12,}\b"), "Bearer [REDACTED_TOKEN]"),
    (
        re.compile(
            r"(?i)\b(api_?key|secret|password|passwd|pwd|token|auth_?token|access_?token)"
            r"\s*([:=])\s*(['\"])[^'\"]{4,}\3"
        ),
        r"\1\2'[REDACTED]'",
    ),
)


class PathValidationError(ValueError):
    """Raised when a caller-supplied path fails workspace containment checks."""


@dataclass(frozen=True, slots=True)
class ValidatedPath:
    """Canonical path verified to reside inside an authorized workspace."""

    canonical_path: Path
    relative_posix: str


def is_skipped_dir_name(name: str) -> bool:
    """Return True if directory name is a common generated/dependency/VCS directory."""
    return name in SKIPPED_DIR_NAMES or name.endswith(".egg-info")


def is_sensitive_file(rel_path: Path | PurePosixPath) -> bool:
    """Return True if the relative path looks like an env, credential, or secret file."""
    name_lower = rel_path.name.lower()
    if name_lower in SENSITIVE_EXACT_NAMES or name_lower.startswith(".env."):
        return True
    if name_lower.startswith(("id_rsa.", "id_ed25519.", "id_ecdsa.", "id_dsa.")):
        return True
    suffix = rel_path.suffix.lower()
    if suffix in SENSITIVE_EXTENSIONS:
        return True
    # Block non-Python credential/secret files such as credentials.json, secrets.yaml, etc.
    if suffix != ".py" and (
        "credential" in name_lower
        or "secret" in name_lower
        or "service_account" in name_lower
        or name_lower.startswith(".coverage")
    ):
        return True
    return False


def is_binary_extension(rel_path: Path | PurePosixPath) -> bool:
    """Return True if the file extension is a known binary/archive/compiled artifact."""
    return rel_path.suffix.lower() in BINARY_EXTENSIONS


def is_binary_bytes(sample: bytes) -> bool:
    """Heuristic binary check using null-byte presence in the leading bytes."""
    return b"\x00" in sample[:8192]


def validate_workspace_path(
    workspace_root: Path,
    relative_path: str,
    *,
    must_exist: bool = False,
) -> ValidatedPath:
    """Validate a caller-supplied relative path against a canonical workspace root.

    Rejects:
    - Empty paths, null bytes, Windows drive prefixes, UNC paths, absolute paths
    - Any '..' traversal segment
    - Symlinks or resolved paths that escape workspace_root
    """
    if not isinstance(relative_path, str) or not relative_path.strip():
        raise PathValidationError("Path must be a non-empty relative path string.")
    if "\x00" in relative_path:
        raise PathValidationError("Path contains a null byte.")

    normalized_raw = relative_path.replace("\\", "/")
    if normalized_raw.startswith("/") or _WINDOWS_DRIVE_RE.match(normalized_raw):
        raise PathValidationError(f"Absolute paths are not allowed: {relative_path!r}.")

    posix_parts = PurePosixPath(normalized_raw).parts
    if not posix_parts:
        raise PathValidationError("Path must not be empty.")
    for part in posix_parts:
        if part in {"", "."}:
            continue
        if part == "..":
            raise PathValidationError(f"Path traversal ('..') is not allowed: {relative_path!r}.")

    clean_parts = [p for p in posix_parts if p not in {"", "."}]
    if not clean_parts:
        raise PathValidationError("Path must refer to a file or subdirectory, not '.' alone.")

    canonical_root = Path(os.path.realpath(workspace_root))
    candidate = canonical_root.joinpath(*clean_parts)
    canonical_candidate = Path(os.path.realpath(candidate))

    try:
        rel_resolved = canonical_candidate.relative_to(canonical_root)
    except ValueError as exc:
        raise PathValidationError(
            f"Path escapes configured workspace root (symlink or traversal): {relative_path!r}."
        ) from exc

    if must_exist and not canonical_candidate.exists():
        raise PathValidationError(
            f"File does not exist in workspace: {PurePosixPath(*clean_parts)}."
        )

    return ValidatedPath(
        canonical_path=canonical_candidate,
        relative_posix=PurePosixPath(*rel_resolved.parts).as_posix(),
    )


def redact_secrets(text: str) -> str:
    """Best-effort redaction of common secret patterns before optional sampling.

    Note: Regex-based redaction is defense-in-depth and cannot guarantee that
    all secrets or sensitive tokens are removed.
    """
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted
