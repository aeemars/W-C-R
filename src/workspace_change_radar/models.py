"""Structured Pydantic output models for Workspace Change Radar MCP tools."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class WorkspaceInfo(BaseModel):
    """Public metadata for an operator-configured workspace (never exposes host paths)."""

    id: str
    name: str


class ListWorkspacesResult(BaseModel):
    """Output of list_workspaces."""

    workspaces: list[WorkspaceInfo]


class WorkspaceOverviewResult(BaseModel):
    """Output of workspace_overview."""

    workspace_id: str
    workspace_name: str
    python_file_count: int
    total_files_seen: int
    detected_metadata: list[str]
    directory_summary: dict[str, int]
    limits_reached: list[str]
    warnings: list[str]
    partial: bool


class SymbolMatch(BaseModel):
    """A single definition, import, or reference match for a Python symbol."""

    rel_path: str
    line: int
    match_type: Literal["definition", "import", "reference"]
    detail: str
    excerpt: str


class FindSymbolResult(BaseModel):
    """Output of find_symbol."""

    workspace_id: str
    symbol: str
    total_matches_found: int
    returned_count: int
    truncated: bool
    incomplete_reason: str | None = None
    matches: list[SymbolMatch]
    limits_reached: list[str]
    warnings: list[str]


class ImpactFinding(BaseModel):
    """A deterministic heuristic impact finding with evidence and confidence."""

    rel_path: str
    line: int | None = None
    confidence: Literal["high", "medium", "low"]
    heuristic: str
    evidence: str


class TestMatch(BaseModel):
    """A probable related test file with match reasons and heuristic flags."""

    rel_path: str
    line: int | None = None
    confidence: Literal["high", "medium", "low"]
    match_reasons: list[str]
    is_naming_heuristic: bool
    evidence: str


class FileIssue(BaseModel):
    """Per-file validation or read issue reported without discarding other results."""

    path: str
    status: Literal["invalid_path", "missing", "unsupported", "ignored", "sensitive", "unreadable"]
    message: str


class ChangedFileImpact(BaseModel):
    """Impact findings for a single validated changed Python file."""

    rel_path: str
    module_name: str
    defined_symbols: list[str]
    direct_importers: list[ImpactFinding]
    likely_affected_modules: list[ImpactFinding]
    symbol_references: list[ImpactFinding]
    probable_tests: list[TestMatch]
    truncated: bool = False


class AnalyzeChangesResult(BaseModel):
    """Output of analyze_changes."""

    workspace_id: str
    heuristics_used: list[str]
    disclaimer: str = Field(
        default=(
            "Heuristic static analysis using Python ast/tokenize only; dynamic imports, "
            "reflection, and runtime-generated code are not traced."
        )
    )
    file_reports: list[ChangedFileImpact]
    per_file_issues: list[FileIssue]
    limits_reached: list[str]
    warnings: list[str]
    partial: bool


class FindRelatedTestsResult(BaseModel):
    """Output of find_related_tests."""

    workspace_id: str
    target: str
    target_kind: Literal["path", "symbol"]
    matches: list[TestMatch]
    truncated: bool
    limits_reached: list[str]
    warnings: list[str]
    disclaimer: str = Field(
        default=(
            "Test discovery uses heuristic naming conventions (test_*.py, *_test.py, tests/) "
            "and static import/symbol matching; it does not execute test suites."
        )
    )
