"""Bounded, read-only repository scanner with symlink, .gitignore, and secret guards."""

from __future__ import annotations

import os
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from threading import Lock

from .config import ScanLimits, WorkspaceConfig
from .gitignore import GitIgnoreMatcher
from .security import (
    is_binary_bytes,
    is_binary_extension,
    is_sensitive_file,
    is_skipped_dir_name,
)

METADATA_FILENAMES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "setup.cfg",
        "setup.py",
        "pytest.ini",
        "tox.ini",
        "ruff.toml",
        ".ruff.toml",
        "mypy.ini",
        "Pipfile",
        "poetry.lock",
        "uv.lock",
    }
)


def is_metadata_filename(name: str) -> bool:
    """Return True if filename is a recognized Python project/test metadata file."""
    if name in METADATA_FILENAMES:
        return True
    return name.startswith("requirements") and name.endswith(".txt")


@dataclass(frozen=True, slots=True)
class ScannedPythonFile:
    """In-memory snapshot of a scanned Python source file."""

    rel_path: str
    canonical_path: Path
    size_bytes: int
    source: str


@dataclass(slots=True)
class WorkspaceScanResult:
    """Result of scanning a configured workspace within operational limits."""

    workspace_id: str
    python_files: list[ScannedPythonFile] = field(default_factory=list)
    metadata_files: list[str] = field(default_factory=list)
    directory_py_counts: dict[str, int] = field(default_factory=dict)
    total_files_seen: int = 0
    warnings: list[str] = field(default_factory=list)
    limits_reached: list[str] = field(default_factory=list)
    gitignore: GitIgnoreMatcher = field(default_factory=GitIgnoreMatcher)
    scanned_at_monotonic: float = 0.0

    def is_partial(self) -> bool:
        """Return True if any scan limit was hit or warnings were recorded."""
        return bool(self.limits_reached or self.warnings)


class WorkspaceScanCache:
    """Bounded, in-memory TTL cache for workspace scans.

    Never writes any index or cache files into the scanned repository.
    Invalidate explicitly via invalidate() or wait for TTL expiration.
    """

    def __init__(self, max_entries: int = 4, ttl_seconds: float = 30.0) -> None:
        self._max_entries = max(0, max_entries)
        self._ttl_seconds = max(0.0, ttl_seconds)
        self._entries: OrderedDict[str, tuple[float, WorkspaceScanResult]] = OrderedDict()
        self._lock = Lock()

    def get(self, workspace_id: str) -> WorkspaceScanResult | None:
        if self._max_entries == 0 or self._ttl_seconds == 0.0:
            return None
        now = time.monotonic()
        with self._lock:
            item = self._entries.get(workspace_id)
            if item is None:
                return None
            ts, result = item
            if now - ts > self._ttl_seconds:
                del self._entries[workspace_id]
                return None
            self._entries.move_to_end(workspace_id)
            return result

    def put(self, workspace_id: str, result: WorkspaceScanResult) -> None:
        if self._max_entries == 0 or self._ttl_seconds == 0.0:
            return
        now = time.monotonic()
        with self._lock:
            self._entries[workspace_id] = (now, result)
            self._entries.move_to_end(workspace_id)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def invalidate(self, workspace_id: str | None = None) -> None:
        with self._lock:
            if workspace_id is None:
                self._entries.clear()
            else:
                self._entries.pop(workspace_id, None)


def _record_limit(result: WorkspaceScanResult, limit_name: str) -> None:
    if limit_name not in result.limits_reached:
        result.limits_reached.append(limit_name)


def scan_workspace(
    workspace: WorkspaceConfig,
    limits: ScanLimits,
    *,
    cache: WorkspaceScanCache | None = None,
) -> WorkspaceScanResult:
    """Scan a workspace for Python files and project metadata within ScanLimits."""
    if cache is not None:
        cached = cache.get(workspace.id)
        if cached is not None:
            return cached

    canonical_root = Path(os.path.realpath(workspace.root_path))
    result = WorkspaceScanResult(
        workspace_id=workspace.id,
        scanned_at_monotonic=time.monotonic(),
    )
    deadline = result.scanned_at_monotonic + limits.max_scan_seconds
    visited_dirs: set[tuple[int, int]] = set()

    # Load root .gitignore if present
    root_gitignore = canonical_root / ".gitignore"
    if root_gitignore.is_file():
        result.gitignore.extend_from_file(
            root_gitignore, workspace_root=canonical_root, base_rel=""
        )

    # Stack of (directory_path, relative_posix, depth)
    stack: list[tuple[Path, str, int]] = [(canonical_root, "", 0)]

    while stack:
        if time.monotonic() >= deadline:
            _record_limit(result, "max_scan_seconds")
            break
        if len(result.python_files) >= limits.max_files:
            _record_limit(result, "max_files")
            break

        current_dir, current_rel, depth = stack.pop()

        try:
            dir_stat = os.stat(current_dir)
            dir_key = (dir_stat.st_dev, dir_stat.st_ino)
        except OSError as exc:
            rel_label = current_rel or "."
            result.warnings.append(f"Unable to stat directory '{rel_label}': {exc}")
            continue

        if dir_key in visited_dirs:
            continue
        visited_dirs.add(dir_key)

        if current_rel:
            gi_path = current_dir / ".gitignore"
            if gi_path.is_file():
                result.gitignore.extend_from_file(
                    gi_path, workspace_root=canonical_root, base_rel=current_rel
                )

        try:
            with os.scandir(current_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            rel_label = current_rel or "."
            result.warnings.append(f"Unable to list directory '{rel_label}': {exc}")
            continue

        subdirs_to_visit: list[tuple[Path, str, int]] = []

        for entry in entries:
            if time.monotonic() >= deadline:
                _record_limit(result, "max_scan_seconds")
                break
            if len(result.python_files) >= limits.max_files:
                _record_limit(result, "max_files")
                break

            name = entry.name
            rel_posix = f"{current_rel}/{name}" if current_rel else name
            rel_pure = PurePosixPath(rel_posix)

            try:
                is_symlink = entry.is_symlink()
                entry_path = Path(current_dir, name)
                canonical_entry = Path(os.path.realpath(entry_path))
                if not canonical_entry.is_relative_to(canonical_root):
                    result.warnings.append(f"Skipped symlink escaping workspace: '{rel_posix}'.")
                    continue
                is_dir = (
                    canonical_entry.is_dir() if is_symlink else entry.is_dir(follow_symlinks=False)
                )
                is_file = (
                    canonical_entry.is_file()
                    if is_symlink
                    else entry.is_file(follow_symlinks=False)
                )
            except OSError as exc:
                result.warnings.append(f"Skipped '{rel_posix}' due to filesystem error: {exc}")
                continue

            if is_dir:
                if is_skipped_dir_name(name):
                    continue
                if result.gitignore.is_ignored(rel_posix, is_dir=True):
                    continue
                if depth + 1 > limits.max_depth:
                    _record_limit(result, "max_depth")
                    continue
                subdirs_to_visit.append((canonical_entry, rel_posix, depth + 1))
                continue

            if not is_file:
                continue

            result.total_files_seen += 1

            if is_sensitive_file(rel_pure) or is_binary_extension(rel_pure):
                continue
            if result.gitignore.is_ignored(rel_posix, is_dir=False):
                continue

            if is_metadata_filename(name):
                result.metadata_files.append(rel_posix)
                continue

            if rel_pure.suffix != ".py":
                continue

            try:
                file_stat = canonical_entry.stat()
                if file_stat.st_size > limits.max_file_bytes:
                    _record_limit(result, "max_file_bytes")
                    result.warnings.append(
                        f"Skipped '{rel_posix}' (size {file_stat.st_size} bytes exceeds "
                        f"max_file_bytes={limits.max_file_bytes})."
                    )
                    continue
                raw_bytes = canonical_entry.read_bytes()
            except OSError as exc:
                result.warnings.append(f"Unable to read '{rel_posix}': {exc}")
                continue

            if is_binary_bytes(raw_bytes):
                result.warnings.append(f"Skipped binary-like file '{rel_posix}'.")
                continue

            try:
                source = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                source = raw_bytes.decode("utf-8", errors="replace")
                result.warnings.append(
                    f"Decoded '{rel_posix}' with replacement characters (non-UTF-8 bytes)."
                )

            result.python_files.append(
                ScannedPythonFile(
                    rel_path=rel_posix,
                    canonical_path=canonical_entry,
                    size_bytes=len(raw_bytes),
                    source=source,
                )
            )
            top_dir = rel_pure.parts[0] if len(rel_pure.parts) > 1 else "."
            result.directory_py_counts[top_dir] = result.directory_py_counts.get(top_dir, 0) + 1

        # Push in reverse sorted order so DFS pops in sorted order
        for sub in reversed(subdirs_to_visit):
            stack.append(sub)

    if cache is not None:
        cache.put(workspace.id, result)
    return result
