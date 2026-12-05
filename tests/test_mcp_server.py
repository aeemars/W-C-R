from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from workspace_change_radar.config import ScanLimits, ServerConfig, WorkspaceConfig
from workspace_change_radar.server import create_server


@asynccontextmanager
async def _connected_client(
    config: ServerConfig,
) -> AsyncIterator[ClientSession]:
    server = create_server(config)
    lowlevel = server._lowlevel_server  # noqa: SLF001

    async with create_client_server_memory_streams() as (client_streams, server_streams):
        client_read, client_write = client_streams
        server_read, server_write = server_streams

        async with anyio.create_task_group() as tg:
            tg.start_soon(
                lowlevel.run,
                server_read,
                server_write,
                lowlevel.create_initialization_options(),
            )
            async with ClientSession(client_read, client_write) as session:
                await session.initialize()
                try:
                    yield session
                finally:
                    tg.cancel_scope.cancel()


def _make_sample_config(tmp_path: Path, *, enable_learning: bool = False) -> ServerConfig:
    repo = tmp_path / "sample"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='sample'\n", encoding="utf-8")
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "core.py").write_text(
        "API_HINT = 'token=\"secret123456\"'\n\ndef compute(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    (repo / "pkg" / "app.py").write_text(
        "from pkg.core import compute\n\ndef main() -> int:\n    return compute(2)\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_core.py").write_text(
        "from pkg.core import compute\n\ndef test_compute():\n    assert compute(1) == 2\n",
        encoding="utf-8",
    )
    return ServerConfig(
        workspaces={
            "sample": WorkspaceConfig(id="sample", name="Sample Repo", root_path=repo.resolve())
        },
        limits=ScanLimits(),
        enable_deprecated_learning_tools=enable_learning,
    )


def test_core_mcp_tools_end_to_end(tmp_path: Path) -> None:
    cfg = _make_sample_config(tmp_path, enable_learning=False)

    async def run() -> None:
        async with _connected_client(cfg) as client:
            tools_res = await client.list_tools()
            tool_names = {t.name for t in tools_res.tools}
            assert tool_names == {
                "list_workspaces",
                "workspace_overview",
                "find_symbol",
                "analyze_changes",
                "find_related_tests",
            }

            ws_res = await client.call_tool("list_workspaces", {})
            assert not ws_res.is_error
            assert ws_res.structured_content is not None
            assert ws_res.structured_content["workspaces"] == [
                {"id": "sample", "name": "Sample Repo"}
            ]
            # Never expose host absolute path
            assert str(tmp_path) not in str(ws_res.structured_content)

            ov_res = await client.call_tool("workspace_overview", {"workspace_id": "sample"})
            assert not ov_res.is_error
            assert ov_res.structured_content is not None
            assert ov_res.structured_content["python_file_count"] == 4

            sym_res = await client.call_tool(
                "find_symbol", {"workspace_id": "sample", "symbol": "compute"}
            )
            assert not sym_res.is_error
            assert sym_res.structured_content is not None
            assert sym_res.structured_content["total_matches_found"] >= 3

            chg_res = await client.call_tool(
                "analyze_changes",
                {"workspace_id": "sample", "changed_paths": ["pkg/core.py"]},
            )
            assert not chg_res.is_error
            assert chg_res.structured_content is not None
            report = chg_res.structured_content["file_reports"][0]
            assert any(f["rel_path"] == "pkg/app.py" for f in report["direct_importers"])
            assert any(t["rel_path"] == "tests/test_core.py" for t in report["probable_tests"])

            tests_res = await client.call_tool(
                "find_related_tests", {"workspace_id": "sample", "target": "pkg/core.py"}
            )
            assert not tests_res.is_error
            assert tests_res.structured_content is not None
            assert any(
                t["rel_path"] == "tests/test_core.py"
                for t in tests_res.structured_content["matches"]
            )

            # Unknown workspace rejected
            bad_ws = await client.call_tool("workspace_overview", {"workspace_id": "missing"})
            assert bad_ws.is_error

            # Invalid identifier rejected
            bad_sym = await client.call_tool(
                "find_symbol", {"workspace_id": "sample", "symbol": "not valid!"}
            )
            assert bad_sym.is_error

    anyio.run(run)
