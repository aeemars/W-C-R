"""MCPServer wiring and STDIO runtime for Workspace Change Radar."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .config import ConfigurationError, ServerConfig, UnknownWorkspaceError, load_config
from .deprecated_learning import register_deprecated_learning_tools
from .impact import (
    analyze_workspace_changes,
    find_related_tests_in_workspace,
    find_symbol_in_workspace,
    get_workspace_overview,
)
from .models import (
    AnalyzeChangesResult,
    FindRelatedTestsResult,
    FindSymbolResult,
    ListWorkspacesResult,
    WorkspaceInfo,
    WorkspaceOverviewResult,
)
from .scanner import WorkspaceScanCache
from .security import PathValidationError

logger = logging.getLogger("workspace_change_radar")

_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def configure_stderr_logging(level: int = logging.INFO) -> None:
    """Configure application logging strictly to stderr (stdout is reserved for MCP)."""
    root_logger = logging.getLogger("workspace_change_radar")
    root_logger.setLevel(level)
    if not root_logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        root_logger.addHandler(handler)
    root_logger.propagate = False


def create_server(config: ServerConfig) -> MCPServer:
    """Create and configure the Workspace Change Radar MCPServer instance."""
    mcp = MCPServer(
        name="Workspace Change Radar",
        version="0.1.0",
        instructions=(
            "Read-only static Python change-impact analysis server. "
            "Call list_workspaces first to discover configured workspace_id values. "
            "All analysis is heuristic (ast + tokenize) and never executes repository code."
        ),
    )

    cache = WorkspaceScanCache(
        max_entries=config.limits.cache_max_entries,
        ttl_seconds=config.limits.cache_ttl_seconds,
    )

    @mcp.tool(
        name="list_workspaces",
        description=(
            "Return the operator-configured workspace IDs and display names without "
            "exposing host filesystem paths or reading project files."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    def list_workspaces() -> ListWorkspacesResult:
        items = [
            WorkspaceInfo(id=ws.id, name=ws.name)
            for ws in sorted(config.workspaces.values(), key=lambda w: w.id)
        ]
        return ListWorkspacesResult(workspaces=items)

    @mcp.tool(
        name="workspace_overview",
        description=(
            "Return Python file counts, detected project/test metadata, a concise "
            "directory summary, and any scan limits or warnings for a configured workspace."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    def workspace_overview(workspace_id: str) -> WorkspaceOverviewResult:
        try:
            workspace = config.get_workspace(workspace_id)
        except UnknownWorkspaceError as exc:
            raise ToolError(str(exc)) from exc
        return get_workspace_overview(workspace, config.limits, cache=cache)

    @mcp.tool(
        name="find_symbol",
        description=(
            "Find likely definitions, imports, and references of a Python identifier "
            "using static ast/tokenize analysis within configured scan and result limits."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    def find_symbol(workspace_id: str, symbol: str) -> FindSymbolResult:
        if not isinstance(symbol, str) or not symbol.strip():
            raise ToolError("symbol must be a non-empty Python identifier.")
        cleaned = symbol.strip()
        if not cleaned.isidentifier():
            raise ToolError(
                f"Invalid Python identifier {cleaned!r}. Provide a valid identifier name."
            )
        try:
            workspace = config.get_workspace(workspace_id)
        except UnknownWorkspaceError as exc:
            raise ToolError(str(exc)) from exc

        return find_symbol_in_workspace(workspace, cleaned, config.limits, cache=cache)

    @mcp.tool(
        name="analyze_changes",
        description=(
            "Analyze the likely static impact of caller-supplied relative file paths "
            "within a configured workspace: direct importers, 2-hop affected modules, "
            "symbol references, probable tests, and per-file issues."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    def analyze_changes(workspace_id: str, changed_paths: list[str]) -> AnalyzeChangesResult:
        if not changed_paths:
            raise ToolError("changed_paths must contain at least one relative file path.")
        if len(changed_paths) > config.limits.max_results:
            raise ToolError(
                f"changed_paths length ({len(changed_paths)}) exceeds "
                f"max_results={config.limits.max_results}."
            )
        try:
            workspace = config.get_workspace(workspace_id)
        except UnknownWorkspaceError as exc:
            raise ToolError(str(exc)) from exc

        return analyze_workspace_changes(workspace, changed_paths, config.limits, cache=cache)

    @mcp.tool(
        name="find_related_tests",
        description=(
            "Find probable tests related to a workspace-relative Python path or a "
            "Python symbol using imports, symbol references, and test naming heuristics."
        ),
        annotations=_READ_ONLY_ANNOTATIONS,
    )
    def find_related_tests(workspace_id: str, target: str) -> FindRelatedTestsResult:
        if not isinstance(target, str) or not target.strip():
            raise ToolError("target must be a non-empty relative Python path or identifier.")
        cleaned = target.strip()
        is_path_like = "/" in cleaned or "\\" in cleaned or cleaned.endswith(".py")
        if not is_path_like and not cleaned.isidentifier():
            raise ToolError(
                f"target {cleaned!r} must be a relative .py path or a valid Python identifier."
            )
        try:
            workspace = config.get_workspace(workspace_id)
        except UnknownWorkspaceError as exc:
            raise ToolError(str(exc)) from exc

        try:
            return find_related_tests_in_workspace(workspace, cleaned, config.limits, cache=cache)
        except PathValidationError as exc:
            raise ToolError(str(exc)) from exc

    if config.enable_deprecated_learning_tools:
        logger.info("Registering opt-in deprecated roots/sampling learning tools.")
        register_deprecated_learning_tools(mcp, config, cache)

    return mcp


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for running Workspace Change Radar over STDIO."""
    configure_stderr_logging()

    parser = argparse.ArgumentParser(
        prog="workspace-change-radar",
        description="Read-only Python MCP server for static workspace change impact analysis.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to TOML configuration file (defaults to WCR_CONFIG environment variable).",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except ConfigurationError as exc:
        logger.error("Startup configuration error: %s", exc)
        return 2

    logger.info(
        "Starting Workspace Change Radar STDIO server with %d configured workspace(s).",
        len(config.workspaces),
    )
    server = create_server(config)
    try:
        server.run(transport="stdio")
    except KeyboardInterrupt:
        logger.info("Received interrupt; shutting down cleanly.")
    except BrokenPipeError:
        logger.info("STDIO pipe closed; shutting down cleanly.")
    return 0
