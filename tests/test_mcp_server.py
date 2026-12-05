from __future__ import annotations

import warnings
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
from mcp.client.session import ClientSession
from mcp.shared.memory import create_client_server_memory_streams
from mcp.types import (
    CreateMessageResult,
    ErrorData,
    ListRootsResult,
    Root,
    TextContent,
)
from pydantic import FileUrl

from workspace_change_radar.config import ScanLimits, ServerConfig, WorkspaceConfig
from workspace_change_radar.server import create_server


@asynccontextmanager
async def _connected_client(
    config: ServerConfig,
    *,
    list_roots_callback: Any = None,
    sampling_callback: Any = None,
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
            async with ClientSession(
                client_read,
                client_write,
                list_roots_callback=list_roots_callback,
                sampling_callback=sampling_callback,
            ) as session:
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


def test_deprecated_roots_and_sampling_states(tmp_path: Path) -> None:
    cfg = _make_sample_config(tmp_path, enable_learning=True)
    configured_root = cfg.workspaces["sample"].root_path
    unconfigured_root = tmp_path / "unconfigured"
    unconfigured_root.mkdir()

    async def run_unsupported() -> None:
        async with _connected_client(cfg) as client:
            r = await client.call_tool("deprecated_discover_roots", {})
            assert not r.is_error
            assert r.structured_content is not None
            assert r.structured_content["status"] == "unsupported"

            s = await client.call_tool(
                "deprecated_summarize_impact_with_sampling",
                {"workspace_id": "sample", "changed_paths": ["pkg/core.py"]},
            )
            assert not s.is_error
            assert s.structured_content is not None
            assert s.structured_content["sampling_status"] == "unsupported"
            assert len(s.structured_content["deterministic_analysis"]["file_reports"]) == 1

    async def roots_cb(_ctx: Any) -> ListRootsResult:
        return ListRootsResult(
            roots=[
                Root(uri=FileUrl(configured_root.as_uri()), name="Configured"),
                Root(uri=FileUrl(unconfigured_root.as_uri()), name="Outside"),
            ]
        )

    async def sampling_declined(_ctx: Any, _params: Any) -> ErrorData:
        return ErrorData(code=-1, message="User declined sampling request.")

    async def sampling_cancelled(_ctx: Any, _params: Any) -> ErrorData:
        return ErrorData(code=-32000, message="Request cancelled by user.")

    async def sampling_malformed(_ctx: Any, _params: Any) -> CreateMessageResult:
        return CreateMessageResult(
            role="assistant",
            content=TextContent(type="text", text="   "),
            model="fake-model",
        )

    captured_prompts: list[str] = []

    async def sampling_success(_ctx: Any, params: Any) -> CreateMessageResult:
        for msg in params.messages:
            if isinstance(msg.content, TextContent):
                captured_prompts.append(msg.content.text)
        return CreateMessageResult(
            role="assistant",
            content=TextContent(
                type="text",
                text="Changing pkg/core.py affects pkg/app.py and tests/test_core.py.",
            ),
            model="fake-model",
        )

    async def run_with_callbacks() -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")

            # Roots intersection + declined sampling
            async with _connected_client(
                cfg, list_roots_callback=roots_cb, sampling_callback=sampling_declined
            ) as client:
                r = await client.call_tool("deprecated_discover_roots", {})
                assert r.structured_content is not None
                assert r.structured_content["status"] == "ok"
                assert r.structured_content["matched_workspace_ids"] == ["sample"]
                statuses = [e["status"] for e in r.structured_content["entries"]]
                assert statuses == ["matched_configured_workspace", "rejected_unconfigured"]

                s = await client.call_tool(
                    "deprecated_summarize_impact_with_sampling",
                    {"workspace_id": "sample", "changed_paths": ["pkg/core.py"]},
                )
                assert s.structured_content is not None
                assert s.structured_content["sampling_status"] == "declined"
                assert len(s.structured_content["deterministic_analysis"]["file_reports"]) == 1

            # Cancelled sampling
            async with _connected_client(cfg, sampling_callback=sampling_cancelled) as client:
                s = await client.call_tool(
                    "deprecated_summarize_impact_with_sampling",
                    {"workspace_id": "sample", "changed_paths": ["pkg/core.py"]},
                )
                assert s.structured_content is not None
                assert s.structured_content["sampling_status"] == "cancelled"
                assert len(s.structured_content["deterministic_analysis"]["file_reports"]) == 1

            # Malformed sampling
            async with _connected_client(cfg, sampling_callback=sampling_malformed) as client:
                s = await client.call_tool(
                    "deprecated_summarize_impact_with_sampling",
                    {"workspace_id": "sample", "changed_paths": ["pkg/core.py"]},
                )
                assert s.structured_content is not None
                assert s.structured_content["sampling_status"] == "malformed"
                assert len(s.structured_content["deterministic_analysis"]["file_reports"]) == 1

            # Successful sampling with opt-in excerpts (verifies redaction note)
            async with _connected_client(cfg, sampling_callback=sampling_success) as client:
                s = await client.call_tool(
                    "deprecated_summarize_impact_with_sampling",
                    {
                        "workspace_id": "sample",
                        "changed_paths": ["pkg/core.py"],
                        "include_excerpts": True,
                    },
                )
                assert s.structured_content is not None
                assert s.structured_content["sampling_status"] == "ok"
                assert "pkg/app.py" in (s.structured_content["model_summary"] or "")
                assert s.structured_content["redaction_note"] is not None
                assert captured_prompts
                assert "secret123456" not in captured_prompts[0]

    anyio.run(run_unsupported)
    anyio.run(run_with_callbacks)
