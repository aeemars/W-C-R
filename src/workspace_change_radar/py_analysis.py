"""Static Python source analysis using stdlib ast and tokenize only.

Never imports, executes, or evaluates code from a scanned repository.
"""

from __future__ import annotations

import ast
import io
import keyword
import tokenize
from dataclasses import dataclass, field
from pathlib import PurePosixPath


@dataclass(frozen=True, slots=True)
class SymbolOccurrence:
    """A symbol definition, import, or reference in a Python file."""

    name: str
    rel_path: str
    line: int
    match_type: str  # "definition", "import", "reference"
    detail: str  # e.g., "function", "class", "variable", "import", "name", "attribute"
    excerpt: str


@dataclass(frozen=True, slots=True)
class ImportRecord:
    """An import statement extracted from AST."""

    rel_path: str
    line: int
    raw_module: str | None
    level: int
    imported_names: tuple[str, ...]
    resolved_modules: tuple[str, ...]
    excerpt: str


@dataclass(slots=True)
class ParsedPythonFile:
    """Static analysis summary for a single Python source file."""

    rel_path: str
    primary_module: str
    module_candidates: tuple[str, ...]
    definitions: list[SymbolOccurrence] = field(default_factory=list)
    imports: list[ImportRecord] = field(default_factory=list)
    references: list[SymbolOccurrence] = field(default_factory=list)
    parse_error: str | None = None


def module_name_candidates(rel_path: str) -> tuple[str, ...]:
    """Derive candidate dotted Python module names from a workspace-relative path."""
    pure = PurePosixPath(rel_path)
    parts = list(pure.parts)
    if not parts:
        return ()

    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    elif parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]

    if not parts:
        return ()

    candidates: list[str] = []
    # Common src-layout or lib-layout stripping
    if len(parts) > 1 and parts[0] in {"src", "lib"}:
        candidates.append(".".join(parts[1:]))
    full = ".".join(parts)
    if full not in candidates:
        candidates.append(full)
    return tuple(candidates)


def _line_excerpt(lines: list[str], lineno: int, max_chars: int) -> str:
    if lineno < 1 or lineno > len(lines):
        return ""
    snippet = lines[lineno - 1].strip()
    if len(snippet) > max_chars:
        return snippet[: max_chars - 3] + "..."
    return snippet


def _resolve_relative_module(
    current_module: str, level: int, raw_module: str | None
) -> tuple[str, ...]:
    """Resolve a relative import (level >= 1) against a module's dotted name."""
    if level <= 0:
        return (raw_module,) if raw_module else ()

    parts = current_module.split(".") if current_module else []
    # For a non-package module a.b.c, level=1 means package a.b (drop 1)
    # Using parts[:-level] gives the base package for level >= 1
    if level > len(parts):
        return (raw_module,) if raw_module else ()

    base_parts = parts[: len(parts) - level]
    if raw_module:
        joined = ".".join([*base_parts, raw_module])
        return (joined,)
    if base_parts:
        return (".".join(base_parts),)
    return ()


def _extract_tokens_fallback(
    source: str,
    rel_path: str,
    lines: list[str],
    max_excerpt_chars: int,
) -> list[SymbolOccurrence]:
    """Use stdlib tokenize to extract identifier occurrences when AST parsing fails."""
    refs: list[SymbolOccurrence] = []
    seen: set[tuple[str, int]] = set()
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok in tokens:
            if tok.type == tokenize.NAME and not keyword.iskeyword(tok.string):
                key = (tok.string, tok.start[0])
                if key not in seen:
                    seen.add(key)
                    refs.append(
                        SymbolOccurrence(
                            name=tok.string,
                            rel_path=rel_path,
                            line=tok.start[0],
                            match_type="reference",
                            detail="token_fallback",
                            excerpt=_line_excerpt(lines, tok.start[0], max_excerpt_chars),
                        )
                    )
    except (tokenize.TokenError, IndentationError):
        pass
    return refs


def parse_python_source(
    rel_path: str,
    source: str,
    *,
    max_excerpt_chars: int = 200,
) -> ParsedPythonFile:
    """Statically parse Python source using ast and tokenize."""
    candidates = module_name_candidates(rel_path)
    primary_module = candidates[0] if candidates else rel_path
    parsed = ParsedPythonFile(
        rel_path=rel_path,
        primary_module=primary_module,
        module_candidates=candidates,
    )
    lines = source.splitlines()

    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError as exc:
        parsed.parse_error = f"SyntaxError at line {exc.lineno}: {exc.msg}"
        parsed.references = _extract_tokens_fallback(source, rel_path, lines, max_excerpt_chars)
        return parsed

    def_positions: set[tuple[str, int]] = set()
    import_positions: set[tuple[str, int]] = set()

    # Walk AST for definitions and imports first
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            detail = "async_function" if isinstance(node, ast.AsyncFunctionDef) else "function"
            parsed.definitions.append(
                SymbolOccurrence(
                    name=node.name,
                    rel_path=rel_path,
                    line=node.lineno,
                    match_type="definition",
                    detail=detail,
                    excerpt=_line_excerpt(lines, node.lineno, max_excerpt_chars),
                )
            )
            def_positions.add((node.name, node.lineno))
        elif isinstance(node, ast.ClassDef):
            parsed.definitions.append(
                SymbolOccurrence(
                    name=node.name,
                    rel_path=rel_path,
                    line=node.lineno,
                    match_type="definition",
                    detail="class",
                    excerpt=_line_excerpt(lines, node.lineno, max_excerpt_chars),
                )
            )
            def_positions.add((node.name, node.lineno))
        elif isinstance(node, ast.Assign):
            # Only record top-level or simple Name assignments as variable definitions
            for target in node.targets:
                if isinstance(target, ast.Name):
                    parsed.definitions.append(
                        SymbolOccurrence(
                            name=target.id,
                            rel_path=rel_path,
                            line=node.lineno,
                            match_type="definition",
                            detail="variable",
                            excerpt=_line_excerpt(lines, node.lineno, max_excerpt_chars),
                        )
                    )
                    def_positions.add((target.id, node.lineno))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            parsed.definitions.append(
                SymbolOccurrence(
                    name=node.target.id,
                    rel_path=rel_path,
                    line=node.lineno,
                    match_type="definition",
                    detail="variable",
                    excerpt=_line_excerpt(lines, node.lineno, max_excerpt_chars),
                )
            )
            def_positions.add((node.target.id, node.lineno))
        elif isinstance(node, ast.Import):
            imported_names = tuple(alias.name for alias in node.names)
            excerpt = _line_excerpt(lines, node.lineno, max_excerpt_chars)
            parsed.imports.append(
                ImportRecord(
                    rel_path=rel_path,
                    line=node.lineno,
                    raw_module=None,
                    level=0,
                    imported_names=imported_names,
                    resolved_modules=imported_names,
                    excerpt=excerpt,
                )
            )
            for alias in node.names:
                for part in alias.name.split("."):
                    import_positions.add((part, node.lineno))
                if alias.asname:
                    import_positions.add((alias.asname, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            imported_names = tuple(alias.name for alias in node.names)
            resolved: list[str] = []
            for base_mod in candidates:
                for r in _resolve_relative_module(base_mod, node.level, node.module):
                    if r not in resolved:
                        resolved.append(r)
                    for name in imported_names:
                        if name != "*":
                            sub_mod = f"{r}.{name}"
                            if sub_mod not in resolved:
                                resolved.append(sub_mod)
            if node.level == 0 and node.module and node.module not in resolved:
                resolved.append(node.module)

            excerpt = _line_excerpt(lines, node.lineno, max_excerpt_chars)
            parsed.imports.append(
                ImportRecord(
                    rel_path=rel_path,
                    line=node.lineno,
                    raw_module=node.module,
                    level=node.level,
                    imported_names=imported_names,
                    resolved_modules=tuple(resolved),
                    excerpt=excerpt,
                )
            )
            if node.module:
                for part in node.module.split("."):
                    import_positions.add((part, node.lineno))
            for alias in node.names:
                if alias.name != "*":
                    import_positions.add((alias.name, node.lineno))
                if alias.asname:
                    import_positions.add((alias.asname, node.lineno))

    # Extract references (Name and Attribute) excluding exact definition/import positions
    seen_refs: set[tuple[str, int, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            key = (node.id, node.lineno, "name")
            if (node.id, node.lineno) in def_positions or (
                node.id,
                node.lineno,
            ) in import_positions:
                continue
            if key not in seen_refs:
                seen_refs.add(key)
                parsed.references.append(
                    SymbolOccurrence(
                        name=node.id,
                        rel_path=rel_path,
                        line=node.lineno,
                        match_type="reference",
                        detail="name",
                        excerpt=_line_excerpt(lines, node.lineno, max_excerpt_chars),
                    )
                )
        elif isinstance(node, ast.Attribute):
            key = (node.attr, node.lineno, "attribute")
            if (node.attr, node.lineno) in import_positions:
                continue
            if key not in seen_refs:
                seen_refs.add(key)
                parsed.references.append(
                    SymbolOccurrence(
                        name=node.attr,
                        rel_path=rel_path,
                        line=node.lineno,
                        match_type="reference",
                        detail="attribute",
                        excerpt=_line_excerpt(lines, node.lineno, max_excerpt_chars),
                    )
                )

    return parsed
