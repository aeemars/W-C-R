"""Practical .gitignore rule parser for workspace scanning."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


@dataclass(frozen=True, slots=True)
class GitIgnoreRule:
    """Single compiled .gitignore rule scoped to a base directory."""

    base_rel: str  # "" for repo root, or "pkg/sub"
    negated: bool
    dir_only: bool
    anchored: bool
    has_slash: bool
    regex: re.Pattern[str]


def _glob_to_regex(pattern: str) -> str:
    """Convert a gitignore glob pattern into a Python regex fragment."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in {"!", "^"}:
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                body = pattern[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


def parse_gitignore_lines(lines: list[str], *, base_rel: str = "") -> list[GitIgnoreRule]:
    """Parse lines from a .gitignore file into compiled GitIgnoreRule objects."""
    rules: list[GitIgnoreRule] = []
    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if not line or line.lstrip().startswith("#"):
            continue
        # Strip trailing unescaped spaces
        line = line.rstrip(" ")
        if not line:
            continue

        negated = False
        if line.startswith("!"):
            negated = True
            line = line[1:]
        elif line.startswith(r"\#") or line.startswith(r"\!"):
            line = line[1:]

        if not line:
            continue

        dir_only = line.endswith("/")
        if dir_only:
            line = line.rstrip("/")
        if not line:
            continue

        anchored = line.startswith("/")
        if anchored:
            line = line.lstrip("/")

        has_slash = "/" in line
        frag = _glob_to_regex(line)
        if anchored or has_slash:
            pattern = re.compile(f"^{frag}$")
        else:
            pattern = re.compile(f"^(?:.*/)?{frag}$")

        rules.append(
            GitIgnoreRule(
                base_rel=base_rel,
                negated=negated,
                dir_only=dir_only,
                anchored=anchored,
                has_slash=has_slash,
                regex=pattern,
            )
        )
    return rules


class GitIgnoreMatcher:
    """Evaluates stacked .gitignore rules against workspace-relative paths."""

    def __init__(self, rules: list[GitIgnoreRule] | None = None) -> None:
        self._rules: list[GitIgnoreRule] = list(rules or [])

    def extend_from_file(
        self, gitignore_path: Path, *, workspace_root: Path, base_rel: str
    ) -> None:
        """Load rules from a .gitignore file if it resides safely inside workspace_root."""
        try:
            canonical = Path(os.path.realpath(gitignore_path))
            canonical_root = Path(os.path.realpath(workspace_root))
            if not canonical.is_relative_to(canonical_root):
                return
            if not canonical.is_file() or canonical.stat().st_size > 256 * 1024:
                return
            text = canonical.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        self._rules.extend(parse_gitignore_lines(text.splitlines(), base_rel=base_rel))

    def is_ignored(self, rel_posix: str, *, is_dir: bool) -> bool:
        """Return True if the relative POSIX path is ignored by loaded rules."""
        ignored = False
        for rule in self._rules:
            if rule.dir_only and not is_dir:
                continue
            if rule.base_rel:
                prefix = f"{rule.base_rel}/"
                if not rel_posix.startswith(prefix):
                    continue
                target = rel_posix[len(prefix) :]
            else:
                target = rel_posix

            if rule.regex.match(target):
                ignored = not rule.negated
            elif not rule.anchored and not rule.has_slash:
                # Also match basename directly
                if rule.regex.match(PurePosixPath(target).name):
                    ignored = not rule.negated
        return ignored
