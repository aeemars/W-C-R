# Workspace Change Radar

A production-minded, read-only, Python-native **Model Context Protocol (MCP)** server that helps engineers understand the likely impact of changes to a Python repository using bounded static analysis.

It uses the official Python MCP SDK v2 (`mcp` / `MCPServer`) over STDIO and Python's standard-library `ast` and `tokenize` modules. It **never** imports, executes, or evaluates code from a scanned repository, and **never** edits files or runs project tooling.

---

## How the Analysis Works

Workspace Change Radar performs **heuristic** static analysis across `.py` files in operator-configured workspaces:

1. **Bounded Repository Scan**: Walks each configured workspace up to configured limits (`max_files`, `max_file_bytes`, `max_depth`, `max_scan_seconds`), respecting `.gitignore` rules and skipping virtual environments, VCS directories, caches, build artifacts, binaries, and sensitive/credential files.
2. **AST & Token Parsing**: Parses Python files with `ast.parse` to extract module candidates, symbol definitions (`class`, `def`, `async def`, top-level/annotated variables), imports (absolute and relative), and `Name`/`Attribute` references. If a file has a `SyntaxError`, it falls back to `tokenize.generate_tokens` to extract identifier references and records a warning.
3. **Impact & Test Heuristics**:
   - `direct_import` (`high` confidence): Other modules whose `import` or `from ... import` resolves to a changed file's module candidates.
   - `reverse_import_2hop` (`medium` confidence): Modules that import a direct importer of the changed file.
   - `symbol_reference` (`high`/`medium`/`low` confidence): Non-test references to symbols defined in a changed file.
   - `test_naming_convention` (`medium`/`low` confidence, marked `is_naming_heuristic=True`): `test_*.py`, `*_test.py`, and `tests/` conventions alongside direct test imports and symbol references.

> **Important:** Static analysis is heuristic and cannot trace dynamic imports (`importlib`), reflection (`getattr`), monkey-patching, or runtime-generated code.

---

## Setup & Local Run

Requires **Python 3.11+** and [`uv`](https://docs.astral.sh/uv/).

```bash
# Install dependencies and dev tools
uv sync --all-groups

# Run tests, linter, formatter check, and type checker
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy src
```

### Running the STDIO Server

Create a TOML configuration file based on [config/workspaces.example.toml](config/workspaces.example.toml) and point `WCR_CONFIG` to it (or pass `--config`):

```bash
export WCR_CONFIG=/ABSOLUTE/PATH/TO/workspaces.toml
uv run workspace-change-radar
```

All MCP protocol traffic uses `stdout`; application logs go exclusively to `stderr` and never log source contents, prompts, secrets, or unnecessary absolute paths.

---

## Workspace & Host Configuration

### 1. Workspaces TOML (`WCR_CONFIG`)

See [config/workspaces.example.toml](config/workspaces.example.toml):

```toml
[server]
enable_deprecated_learning_tools = false

[limits]
max_files = 2000
max_file_bytes = 524288
max_results = 100
max_excerpt_chars = 200
max_scan_seconds = 10.0
max_depth = 20
cache_max_entries = 4
cache_ttl_seconds = 30.0

[[workspaces]]
id = "sample-python-repo"
name = "Sample Python Repository"
path = "/ABSOLUTE/PATH/TO/your-python-repo"
```

### 2. MCP Host Configuration

See [config/mcp_host_config.example.json](config/mcp_host_config.example.json). Replace `/ABSOLUTE/PATH/TO/...` placeholders with your own paths:

```json
{
  "mcpServers": {
    "workspace-change-radar": {
      "command": "uv",
      "args": [
        "--directory",
        "/ABSOLUTE/PATH/TO/workspace-change-radar",
        "run",
        "workspace-change-radar"
      ],
      "env": {
        "WCR_CONFIG": "/ABSOLUTE/PATH/TO/workspaces.toml"
      }
    }
  }
}
```

---

## Available MCP Tools

### `list_workspaces`
Returns configured workspace IDs and display names without exposing host filesystem paths or reading project files.
- **Input:** `{}`
- **Output:** `{"workspaces": [{"id": "sample-python-repo", "name": "Sample Python Repository"}]}`

### `workspace_overview`
Reports Python file count within limits, detected project/test metadata (`pyproject.toml`, `setup.cfg`, `requirements*.txt`, `pytest.ini`, etc.), a concise relative directory summary, and any limits or warnings.
- **Input:** `{"workspace_id": "sample-python-repo"}`

### `find_symbol`
Finds likely definitions, imports, and references for a Python identifier across `.py` files.
- **Input:** `{"workspace_id": "sample-python-repo", "symbol": "calculate_discount"}`
- **Output:** Match list with `rel_path`, `line`, `match_type` (`definition` | `import` | `reference`), `detail`, bounded `excerpt`, and `truncated`/`incomplete_reason` flags.

### `analyze_changes`
Analyzes caller-supplied workspace-relative paths for direct importers, 2-hop affected modules, symbol references, probable tests, and per-file issues (`invalid_path`, `missing`, `unsupported`, `ignored`, `sensitive`, `unreadable`).
- **Input:** `{"workspace_id": "sample-python-repo", "changed_paths": ["src/billing/pricing.py"]}`

### `find_related_tests`
Finds probable tests for a relative `.py` path or a Python symbol using imports, symbol references, and naming heuristics (`test_*.py`, `*_test.py`, `tests/`).
- **Input:** `{"workspace_id": "sample-python-repo", "target": "src/billing/invoice.py"}`

---

## Security & Privacy Behavior

- **Explicit Allowlist:** Only workspaces configured in `WCR_CONFIG` are accessible. Unknown `workspace_id` values are rejected; the server never falls back to CWD, `$HOME`, or arbitrary paths.
- **Path Containment:** Rejects absolute paths, `..` traversal, null bytes, and symlinks resolving outside the canonical workspace root.
- **Sensitive & Irrelevant Exclusions:** Skips `.env`, `.env.*`, `*.pem`, `*.key`, `credentials*`, `secrets*` (non-`.py`), `.git`, `.venv`/`venv`, `node_modules`, `__pycache__`, `dist`, `build`, caches, and binary files, plus `.gitignore` matches.
- **No Persistent Repo State:** Never writes indexes or cache files into scanned repositories. An optional bounded in-memory TTL cache (`WorkspaceScanCache`) is used only in RAM.

---

## Scan Limits, Partial Results & Known Gaps

- **Limits:** `max_files`, `max_file_bytes`, `max_results`, `max_excerpt_chars`, `max_scan_seconds`, and `max_depth` bound memory and latency.
- **Partial Results:** Unreadable files, `SyntaxError` files, symlink escapes, or hit scan limits produce `warnings` / `limits_reached` / `per_file_issues` without failing the entire request.
- **Known Gaps:** Dynamic imports, star-import re-exports, runtime monkey-patching, and non-Python files are not traced. Caller-supplied `changed_paths` are used directly (no `git` subprocesses in this release).
- **Future Extensions:** Remote HTTP/Streamable HTTP transport can be added later on top of the transport-independent `impact` and `scanner` modules.

---

## Optional Deprecated Learning Exercise (Roots & Sampling)

Both MCP **roots** and server-initiated **sampling** are **deprecated** as of the **2026-07-28 MCP specification (SEP-2577)** and are **not** recommended production architecture. The core server works completely without them.

To experiment with them for learning:
1. Set `enable_deprecated_learning_tools = true` in `[server]` (or `WCR_ENABLE_DEPRECATED_LEARNING=1`).
2. Two clearly labelled tools are registered:
   - `deprecated_discover_roots`: Calls `ctx.session.list_roots()` and intersects `file://` URIs against the operator-configured workspace allowlist. Client roots **never** grant access to unconfigured directories.
   - `deprecated_summarize_impact_with_sampling`: Runs deterministic `analyze_changes` first, then requests a bounded summary from the connected client's model (`ctx.session.create_message`). Source excerpts are excluded by default (`include_excerpts=false`); when opted in, best-effort regex secret redaction is applied (with an explicit warning that redaction cannot guarantee all secrets are removed). Unsupported capability, decline, cancellation, malformed responses, or missing back-channels never break deterministic results.

---

## Design Assumptions

- Workspaces are local directories explicitly configured by the operator before server startup.
- Python packages use standard or `src/` / `lib/` layouts for dotted module resolution.
- An example fixture repository is included under [examples/sample_repo](examples/sample_repo).

---

## Troubleshooting

- **`Startup configuration error: No configuration file provided`**: Set `WCR_CONFIG` to your TOML file or pass `--config /path/to/workspaces.toml`.
- **`Unknown workspace_id`**: Call `list_workspaces` to see the configured IDs.
- **Partial results (`truncated: true` or `limits_reached`)**: Increase `[limits]` in your TOML config if scanning a larger repository.
