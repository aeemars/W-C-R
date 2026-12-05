"""Deterministic heuristic impact analysis and test discovery."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Literal

from .config import ScanLimits, WorkspaceConfig
from .models import (
    AnalyzeChangesResult,
    ChangedFileImpact,
    FileIssue,
    FindRelatedTestsResult,
    FindSymbolResult,
    ImpactFinding,
    SymbolMatch,
    TestMatch,
    WorkspaceOverviewResult,
)
from .py_analysis import ParsedPythonFile, parse_python_source
from .scanner import WorkspaceScanCache, WorkspaceScanResult, scan_workspace
from .security import (
    PathValidationError,
    is_binary_extension,
    is_sensitive_file,
    validate_workspace_path,
)

ANALYZE_HEURISTICS: list[str] = [
    "direct_import: AST import / from-import matching candidate module names",
    "reverse_import_2hop: transitive importers of directly importing modules",
    "symbol_reference: AST Name/Attribute/token matches for symbols defined in changed files",
    "test_naming_convention: heuristic test_*.py, *_test.py, and tests/ path matching",
]


def is_test_file(rel_path: str) -> bool:
    """Return True if a relative .py path follows common Python test file conventions."""
    pure = PurePosixPath(rel_path)
    if pure.suffix != ".py":
        return False
    name = pure.name
    if name.startswith("test_") or name.endswith("_test.py"):
        return True
    return any(part in {"tests", "test"} for part in pure.parts[:-1])


def _parse_scanned_files(
    scan: WorkspaceScanResult, limits: ScanLimits
) -> tuple[dict[str, ParsedPythonFile], list[str]]:
    parsed_by_path: dict[str, ParsedPythonFile] = {}
    warnings = list(scan.warnings)
    for sf in scan.python_files:
        parsed = parse_python_source(
            sf.rel_path,
            sf.source,
            max_excerpt_chars=limits.max_excerpt_chars,
        )
        parsed_by_path[sf.rel_path] = parsed
        if parsed.parse_error:
            warnings.append(
                f"Malformed Python in '{sf.rel_path}' ({parsed.parse_error}); used token fallback."
            )
    return parsed_by_path, warnings


def _module_matches_candidates(
    resolved_modules: tuple[str, ...], candidates: tuple[str, ...]
) -> str | None:
    """Return the matching candidate module name if any resolved import matches."""
    cand_set = set(candidates)
    for mod in resolved_modules:
        if mod in cand_set:
            return mod
        for cand in candidates:
            if mod.startswith(f"{cand}."):
                return cand
    return None


def _build_reverse_import_map(
    parsed_by_path: dict[str, ParsedPythonFile],
) -> dict[str, list[tuple[str, int, str]]]:
    """Map target_rel_path -> list of (importer_rel_path, line, excerpt)."""
    module_to_paths: dict[str, list[str]] = {}
    for rel_path, parsed in parsed_by_path.items():
        for cand in parsed.module_candidates:
            module_to_paths.setdefault(cand, []).append(rel_path)

    reverse_map: dict[str, list[tuple[str, int, str]]] = {p: [] for p in parsed_by_path}
    seen_edges: set[tuple[str, str, int]] = set()

    for importer_path, parsed in parsed_by_path.items():
        for imp in parsed.imports:
            for resolved_mod in imp.resolved_modules:
                targets = module_to_paths.get(resolved_mod, ())
                for target_path in targets:
                    if target_path == importer_path:
                        continue
                    edge = (target_path, importer_path, imp.line)
                    if edge not in seen_edges:
                        seen_edges.add(edge)
                        reverse_map[target_path].append((importer_path, imp.line, imp.excerpt))
    return reverse_map


def get_workspace_overview(
    workspace: WorkspaceConfig,
    limits: ScanLimits,
    *,
    cache: WorkspaceScanCache | None = None,
) -> WorkspaceOverviewResult:
    """Produce a concise, read-only overview of a configured workspace."""
    scan = scan_workspace(workspace, limits, cache=cache)
    sorted_dirs = dict(sorted(scan.directory_py_counts.items()))
    return WorkspaceOverviewResult(
        workspace_id=workspace.id,
        workspace_name=workspace.name,
        python_file_count=len(scan.python_files),
        total_files_seen=scan.total_files_seen,
        detected_metadata=sorted(scan.metadata_files),
        directory_summary=sorted_dirs,
        limits_reached=list(scan.limits_reached),
        warnings=list(scan.warnings),
        partial=scan.is_partial(),
    )


def find_symbol_in_workspace(
    workspace: WorkspaceConfig,
    symbol: str,
    limits: ScanLimits,
    *,
    cache: WorkspaceScanCache | None = None,
) -> FindSymbolResult:
    """Find definitions, imports, and likely references of a Python identifier."""
    scan = scan_workspace(workspace, limits, cache=cache)
    parsed_by_path, warnings = _parse_scanned_files(scan, limits)

    all_matches: list[SymbolMatch] = []
    for rel_path in sorted(parsed_by_path):
        parsed = parsed_by_path[rel_path]
        for occ in parsed.definitions:
            if occ.name == symbol:
                all_matches.append(
                    SymbolMatch(
                        rel_path=occ.rel_path,
                        line=occ.line,
                        match_type="definition",
                        detail=occ.detail,
                        excerpt=occ.excerpt,
                    )
                )
        for imp in parsed.imports:
            matched_import = symbol in imp.imported_names or any(
                symbol in mod.split(".") for mod in imp.resolved_modules
            )
            if matched_import:
                all_matches.append(
                    SymbolMatch(
                        rel_path=imp.rel_path,
                        line=imp.line,
                        match_type="import",
                        detail="from_import"
                        if imp.raw_module is not None or imp.level > 0
                        else "import",
                        excerpt=imp.excerpt,
                    )
                )
        for occ in parsed.references:
            if occ.name == symbol:
                all_matches.append(
                    SymbolMatch(
                        rel_path=occ.rel_path,
                        line=occ.line,
                        match_type="reference",
                        detail=occ.detail,
                        excerpt=occ.excerpt,
                    )
                )

    # Sort deterministically: definitions first, then imports, then references
    order = {"definition": 0, "import": 1, "reference": 2}
    all_matches.sort(key=lambda m: (order[m.match_type], m.rel_path, m.line))

    total_found = len(all_matches)
    truncated = total_found > limits.max_results
    returned = all_matches[: limits.max_results]
    limits_reached = list(scan.limits_reached)
    if truncated and "max_results" not in limits_reached:
        limits_reached.append("max_results")

    incomplete_reasons: list[str] = []
    if truncated:
        incomplete_reasons.append(
            f"Results capped at max_results={limits.max_results} (found {total_found})."
        )
    if scan.limits_reached:
        incomplete_reasons.append(f"Workspace scan hit limit(s): {', '.join(scan.limits_reached)}.")
    if any(p.parse_error for p in parsed_by_path.values()):
        incomplete_reasons.append(
            "One or more Python files had syntax errors and used token-based fallback."
        )

    return FindSymbolResult(
        workspace_id=workspace.id,
        symbol=symbol,
        total_matches_found=total_found,
        returned_count=len(returned),
        truncated=truncated or scan.is_partial(),
        incomplete_reason=" ".join(incomplete_reasons) if incomplete_reasons else None,
        matches=returned,
        limits_reached=limits_reached,
        warnings=warnings,
    )


def _match_tests_for_target(
    *,
    target_rel_path: str | None,
    target_candidates: tuple[str, ...],
    target_symbols: set[str],
    parsed_by_path: dict[str, ParsedPythonFile],
    reverse_map: dict[str, list[tuple[str, int, str]]],
    max_results: int,
) -> tuple[list[TestMatch], bool]:
    """Collect probable test files for a changed file or symbol."""
    test_scores: dict[str, TestMatch] = {}

    # 1. Direct importers that are test files
    if target_rel_path and target_rel_path in reverse_map:
        for importer_path, line, excerpt in reverse_map[target_rel_path]:
            if is_test_file(importer_path):
                test_scores[importer_path] = TestMatch(
                    rel_path=importer_path,
                    line=line,
                    confidence="high",
                    match_reasons=["direct_import"],
                    is_naming_heuristic=False,
                    evidence=excerpt or f"Imports {target_rel_path}",
                )

    # 2. Symbol references in test files
    if target_symbols:
        for rel_path, parsed in sorted(parsed_by_path.items()):
            if not is_test_file(rel_path) or rel_path == target_rel_path:
                continue
            for occ in parsed.references:
                if occ.name in target_symbols:
                    existing = test_scores.get(rel_path)
                    if existing is None:
                        test_scores[rel_path] = TestMatch(
                            rel_path=rel_path,
                            line=occ.line,
                            confidence="medium",
                            match_reasons=[f"symbol_reference:{occ.name}"],
                            is_naming_heuristic=False,
                            evidence=occ.excerpt or f"References '{occ.name}'",
                        )
                    elif f"symbol_reference:{occ.name}" not in existing.match_reasons:
                        existing.match_reasons.append(f"symbol_reference:{occ.name}")
                    break
            # Also check direct import matching candidates if target_rel_path wasn't in scan
            if rel_path not in test_scores and target_candidates:
                for imp in parsed.imports:
                    matched = _module_matches_candidates(imp.resolved_modules, target_candidates)
                    if matched:
                        test_scores[rel_path] = TestMatch(
                            rel_path=rel_path,
                            line=imp.line,
                            confidence="high",
                            match_reasons=[f"direct_import:{matched}"],
                            is_naming_heuristic=False,
                            evidence=imp.excerpt,
                        )
                        break

    # 3. Heuristic naming convention match (test_<stem>.py, <stem>_test.py)
    stems: set[str] = set()
    if target_rel_path:
        stem = PurePosixPath(target_rel_path).stem
        if stem and stem != "__init__":
            stems.add(stem.lower())
    for sym in target_symbols:
        if len(sym) >= 3:
            stems.add(sym.lower())

    if stems:
        for rel_path in sorted(parsed_by_path):
            if not is_test_file(rel_path) or rel_path == target_rel_path:
                continue
            test_stem = PurePosixPath(rel_path).stem.lower()
            matched_stem = next(
                (
                    s
                    for s in sorted(stems)
                    if test_stem == f"test_{s}"
                    or test_stem == f"{s}_test"
                    or f"_{s}" in test_stem
                    or f"{s}_" in test_stem
                ),
                None,
            )
            if matched_stem:
                existing = test_scores.get(rel_path)
                reason = f"naming_convention_heuristic:{matched_stem}"
                if existing is None:
                    exact = test_stem in {f"test_{matched_stem}", f"{matched_stem}_test"}
                    test_scores[rel_path] = TestMatch(
                        rel_path=rel_path,
                        line=None,
                        confidence="medium" if exact else "low",
                        match_reasons=[reason],
                        is_naming_heuristic=True,
                        evidence=(
                            f"Test filename '{PurePosixPath(rel_path).name}' "
                            f"matches '{matched_stem}'"
                        ),
                    )
                elif reason not in existing.match_reasons:
                    existing.match_reasons.append(reason)

    conf_rank = {"high": 0, "medium": 1, "low": 2}
    ordered = sorted(
        test_scores.values(),
        key=lambda t: (conf_rank[t.confidence], t.rel_path),
    )
    truncated = len(ordered) > max_results
    return ordered[:max_results], truncated


def analyze_workspace_changes(
    workspace: WorkspaceConfig,
    changed_paths: list[str],
    limits: ScanLimits,
    *,
    cache: WorkspaceScanCache | None = None,
) -> AnalyzeChangesResult:
    """Analyze likely impact of caller-supplied changed paths within a workspace."""
    scan = scan_workspace(workspace, limits, cache=cache)
    parsed_by_path, warnings = _parse_scanned_files(scan, limits)
    reverse_map = _build_reverse_import_map(parsed_by_path)

    file_reports: list[ChangedFileImpact] = []
    per_file_issues: list[FileIssue] = []
    seen_paths: set[str] = set()

    for raw_path in changed_paths:
        try:
            validated = validate_workspace_path(workspace.root_path, raw_path, must_exist=False)
        except PathValidationError as exc:
            per_file_issues.append(
                FileIssue(path=raw_path, status="invalid_path", message=str(exc))
            )
            continue

        rel_posix = validated.relative_posix
        if rel_posix in seen_paths:
            continue
        seen_paths.add(rel_posix)

        rel_pure = PurePosixPath(rel_posix)
        if is_sensitive_file(rel_pure):
            per_file_issues.append(
                FileIssue(
                    path=rel_posix,
                    status="sensitive",
                    message="Refused to read sensitive/credential/environment file.",
                )
            )
            continue

        if scan.gitignore.is_ignored(rel_posix, is_dir=False):
            per_file_issues.append(
                FileIssue(
                    path=rel_posix,
                    status="ignored",
                    message="File is ignored by .gitignore rules.",
                )
            )
            continue

        if not validated.canonical_path.exists():
            per_file_issues.append(
                FileIssue(
                    path=rel_posix,
                    status="missing",
                    message="File does not exist in the workspace.",
                )
            )
            continue

        if not validated.canonical_path.is_file():
            per_file_issues.append(
                FileIssue(
                    path=rel_posix,
                    status="unsupported",
                    message="Path is not a regular file.",
                )
            )
            continue

        if rel_pure.suffix != ".py" or is_binary_extension(rel_pure):
            per_file_issues.append(
                FileIssue(
                    path=rel_posix,
                    status="unsupported",
                    message="Only Python (.py) source files are supported in this release.",
                )
            )
            continue

        parsed = parsed_by_path.get(rel_posix)
        if parsed is None:
            # File may have been excluded by max_files or added after cache; try bounded read
            try:
                stat_res = validated.canonical_path.stat()
                if stat_res.st_size > limits.max_file_bytes:
                    per_file_issues.append(
                        FileIssue(
                            path=rel_posix,
                            status="unreadable",
                            message=(
                                f"File size ({stat_res.st_size} bytes) exceeds "
                                f"max_file_bytes={limits.max_file_bytes}."
                            ),
                        )
                    )
                    continue
                src = validated.canonical_path.read_text(encoding="utf-8", errors="replace")
                parsed = parse_python_source(
                    rel_posix, src, max_excerpt_chars=limits.max_excerpt_chars
                )
            except OSError as exc:
                per_file_issues.append(
                    FileIssue(
                        path=rel_posix,
                        status="unreadable",
                        message=f"Unable to read file: {exc}",
                    )
                )
                continue

        defined_symbols = sorted(
            {
                d.name
                for d in parsed.definitions
                if len(d.name) >= 2 and not (d.name.startswith("__") and d.name.endswith("__"))
            }
        )

        # Direct importers (non-test files)
        direct_importers: list[ImpactFinding] = []
        direct_importer_paths: set[str] = set()
        for importer_path, line, excerpt in sorted(reverse_map.get(rel_posix, [])):
            if not is_test_file(importer_path):
                direct_importer_paths.add(importer_path)
                direct_importers.append(
                    ImpactFinding(
                        rel_path=importer_path,
                        line=line,
                        confidence="high",
                        heuristic="direct_import",
                        evidence=excerpt or f"Imports {parsed.primary_module}",
                    )
                )

        # Transitive 2-hop affected modules
        likely_affected: list[ImpactFinding] = []
        seen_affected: set[str] = set()
        for mid_path in sorted(direct_importer_paths):
            for hop2_path, line, excerpt in sorted(reverse_map.get(mid_path, [])):
                if (
                    hop2_path == rel_posix
                    or hop2_path in direct_importer_paths
                    or hop2_path in seen_affected
                    or is_test_file(hop2_path)
                ):
                    continue
                seen_affected.add(hop2_path)
                likely_affected.append(
                    ImpactFinding(
                        rel_path=hop2_path,
                        line=line,
                        confidence="medium",
                        heuristic="reverse_import_2hop",
                        evidence=f"Via '{mid_path}': {excerpt}",
                    )
                )

        # Symbol references across non-test files
        symbol_refs: list[ImpactFinding] = []
        sym_set = set(defined_symbols)
        if sym_set:
            for other_path in sorted(parsed_by_path):
                if other_path == rel_posix or is_test_file(other_path):
                    continue
                other_parsed = parsed_by_path[other_path]
                for occ in other_parsed.references:
                    if occ.name in sym_set:
                        conf: Literal["high", "medium", "low"] = (
                            "high" if other_path in direct_importer_paths else "low"
                        )
                        symbol_refs.append(
                            ImpactFinding(
                                rel_path=other_path,
                                line=occ.line,
                                confidence=conf,
                                heuristic="symbol_reference",
                                evidence=f"References '{occ.name}': {occ.excerpt}",
                            )
                        )

        probable_tests, tests_truncated = _match_tests_for_target(
            target_rel_path=rel_posix,
            target_candidates=parsed.module_candidates,
            target_symbols=sym_set,
            parsed_by_path=parsed_by_path,
            reverse_map=reverse_map,
            max_results=limits.max_results,
        )

        truncated = (
            len(direct_importers) > limits.max_results
            or len(likely_affected) > limits.max_results
            or len(symbol_refs) > limits.max_results
            or tests_truncated
        )

        file_reports.append(
            ChangedFileImpact(
                rel_path=rel_posix,
                module_name=parsed.primary_module,
                defined_symbols=defined_symbols[: limits.max_results],
                direct_importers=direct_importers[: limits.max_results],
                likely_affected_modules=likely_affected[: limits.max_results],
                symbol_references=symbol_refs[: limits.max_results],
                probable_tests=probable_tests,
                truncated=truncated,
            )
        )

    return AnalyzeChangesResult(
        workspace_id=workspace.id,
        heuristics_used=list(ANALYZE_HEURISTICS),
        file_reports=file_reports,
        per_file_issues=per_file_issues,
        limits_reached=list(scan.limits_reached),
        warnings=warnings,
        partial=scan.is_partial() or bool(per_file_issues),
    )


def find_related_tests_in_workspace(
    workspace: WorkspaceConfig,
    target: str,
    limits: ScanLimits,
    *,
    cache: WorkspaceScanCache | None = None,
) -> FindRelatedTestsResult:
    """Find probable tests related to a Python relative path or Python identifier."""
    target_stripped = target.strip()
    is_path_target = (
        "/" in target_stripped or "\\" in target_stripped or target_stripped.endswith(".py")
    )

    target_rel_path: str | None = None
    target_candidates: tuple[str, ...] = ()
    target_symbols: set[str] = set()

    if is_path_target:
        validated = validate_workspace_path(workspace.root_path, target_stripped, must_exist=False)
        target_rel_path = validated.relative_posix

    scan = scan_workspace(workspace, limits, cache=cache)
    parsed_by_path, warnings = _parse_scanned_files(scan, limits)
    reverse_map = _build_reverse_import_map(parsed_by_path)

    if is_path_target and target_rel_path is not None:
        parsed_target = parsed_by_path.get(target_rel_path)
        if parsed_target is not None:
            target_candidates = parsed_target.module_candidates
            target_symbols = {
                d.name
                for d in parsed_target.definitions
                if len(d.name) >= 2 and not (d.name.startswith("__") and d.name.endswith("__"))
            }
        else:
            from .py_analysis import module_name_candidates

            target_candidates = module_name_candidates(target_rel_path)
    else:
        target_symbols = {target_stripped}

    matches, truncated = _match_tests_for_target(
        target_rel_path=target_rel_path,
        target_candidates=target_candidates,
        target_symbols=target_symbols,
        parsed_by_path=parsed_by_path,
        reverse_map=reverse_map,
        max_results=limits.max_results,
    )

    limits_reached = list(scan.limits_reached)
    if truncated and "max_results" not in limits_reached:
        limits_reached.append("max_results")

    return FindRelatedTestsResult(
        workspace_id=workspace.id,
        target=target_rel_path or target_stripped,
        target_kind="path" if is_path_target else "symbol",
        matches=matches,
        truncated=truncated or scan.is_partial(),
        limits_reached=limits_reached,
        warnings=warnings,
    )
