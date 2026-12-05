# Workspace Change Radar

A read-only Python **MCP server** (Python SDK v2 `MCPServer`, STDIO transport) that estimates the impact of changes in Python repositories using stdlib `ast` and `tokenize`. It never executes repository code, edits files, or runs project tooling.

## How It Works

1. **Bounded scan**: Walks operator-configured workspaces within `ScanLimits`, honoring `.gitignore` and skipping VCS, virtualenvs, caches, binaries, and credential/secret files.
2. **Static analysis**: Extracts module names, definitions, imports, and references via `ast` (with `tokenize` fallback on `SyntaxError`).
3. **Heuristic impact & test matching**: Reports direct importers (`high`), 2-hop reverse importers (`medium`), symbol references, and probable tests (`test_*.py`, `*_test.py`, `tests/`).

> Static analysis is heuristic; dynamic imports, reflection, and runtime-generated code are not traced.

## Setup & Commands

Requires **Python 3.11+** and `uv`.

```bash
uv sync --all-groups
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy src
```

Run the STDIO server:

```bash
export WCR_CONFIG=/ABSOLUTE/PATH/TO/workspaces.toml
uv run workspace-change-radar
```

- Example workspace config: [config/workspaces.example.toml](config/workspaces.example.toml)
- Example MCP host config: [config/mcp_host_config.example.json](config/mcp_host_config.example.json)
- Real Python example: [examples/stock-sentinel](examples/stock-sentinel)
- Small deterministic test fixture: [tests/fixtures/billing_fixture](tests/fixtures/billing_fixture)

## Analyze Stock Sentinel

The example workspace contains the Python backend subtree from [Stock Sentinel](https://github.com/aeemars/Stock-Sentinel), pinned at commit `aa3698ec401cbb1b840b23979eca025aa7ae04e8`. It includes the upstream MIT license and attribution in [UPSTREAM.md](examples/stock-sentinel/UPSTREAM.md).

W-C-R reads and statically analyzes this snapshot. It does not run the web app, install Stock Sentinel dependencies, connect to Yahoo Finance or OpenRouter, or access a database. To use the snapshot, copy `config/workspaces.example.toml` to `workspaces.local.toml` at the W-C-R repository root, keep the `stock-sentinel` workspace entry, and replace its placeholder path with the absolute path to `examples/stock-sentinel`. Point `WCR_CONFIG` at that local config file before starting the STDIO server.

The small billing fixture remains under `tests/fixtures/` for stable unit-level analysis checks; it is no longer presented as the example project.

## Tools

| Tool | Purpose |
| --- | --- |
| `list_workspaces` | Lists configured workspace IDs and names (no host paths). |
| `workspace_overview` | Python file count, metadata files, directory summary, limits/warnings. |
| `find_symbol` | Definitions, imports, and references for a Python identifier. |
| `analyze_changes` | Direct importers, 2-hop affected modules, symbol refs, probable tests, and per-file issues for relative paths. |
| `find_related_tests` | Probable tests for a relative `.py` path or symbol. |

## Security, Limits & Gaps

- **Allowlist only**: Requires a configured `workspace_id`; rejects unknown IDs, absolute paths, `..` traversal, null bytes, and symlink escapes.
- **Read-only & private**: Logs to `stderr` only; never writes indexes into scanned repos; skips `.env*`, keys, certificates, and non-`.py` secret files.
- **Bounded & resilient**: Enforces `max_files`, `max_file_bytes`, `max_results`, `max_excerpt_chars`, `max_scan_seconds`, and `max_depth`, returning partial results and warnings on unreadable or malformed files.
- **Scope**: Python `.py` files only; caller supplies `changed_paths` (no `git` subprocesses); HTTP transport is a future extension.

## Deprecated Roots & Sampling Exercise (Opt-In)

MCP `roots` and `sampling` are **deprecated** (2026-07-28 / SEP-2577). The core server does not use them. Set `enable_deprecated_learning_tools = true` (or `WCR_ENABLE_DEPRECATED_LEARNING=1`) to enable two learning tools:

- `deprecated_discover_roots`: Intersects client `file://` roots with the configured workspace allowlist (never expands permissions).
- `deprecated_summarize_impact_with_sampling`: Runs deterministic `analyze_changes` first, then requests a bounded client-model summary without breaking deterministic results on failure. Excerpts are off by default; if enabled, best-effort regex secret redaction is applied (not guaranteed).
