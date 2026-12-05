from __future__ import annotations

import os
from pathlib import Path

from workspace_change_radar.config import ScanLimits, WorkspaceConfig
from workspace_change_radar.impact import (
    analyze_workspace_changes,
    find_related_tests_in_workspace,
    find_symbol_in_workspace,
    get_workspace_overview,
)
from workspace_change_radar.py_analysis import parse_python_source


def test_parse_python_definitions_imports_references_and_malformed() -> None:
    src = """
from .helper import compute_tax

class TaxEngine:
    def run(self, amount: float) -> float:
        return compute_tax(amount)
"""
    parsed = parse_python_source("src/pkg/engine.py", src)
    assert parsed.primary_module == "pkg.engine"
    assert parsed.parse_error is None
    def_names = {d.name for d in parsed.definitions}
    assert {"TaxEngine", "run"} <= def_names
    assert any("pkg.helper" in imp.resolved_modules for imp in parsed.imports)
    assert any(ref.name == "compute_tax" for ref in parsed.references)

    bad_src = "def broken(:\n    compute_tax(10)\n"
    bad_parsed = parse_python_source("src/pkg/broken.py", bad_src)
    assert bad_parsed.parse_error is not None
    assert any(
        ref.name == "compute_tax" and ref.detail == "token_fallback"
        for ref in bad_parsed.references
    )


def test_billing_fixture_impact_and_tests() -> None:
    billing_fixture = Path(__file__).resolve().parent / "fixtures" / "billing_fixture"
    ws = WorkspaceConfig(id="sample", name="Sample", root_path=billing_fixture.resolve())
    limits = ScanLimits()

    overview = get_workspace_overview(ws, limits)
    assert overview.python_file_count == 6
    assert "pyproject.toml" in overview.detected_metadata

    sym = find_symbol_in_workspace(ws, "calculate_discount", limits)
    match_types = {m.match_type for m in sym.matches}
    assert {"definition", "import", "reference"} <= match_types
    assert any(
        m.rel_path == "src/billing/pricing.py" and m.match_type == "definition" for m in sym.matches
    )

    impact = analyze_workspace_changes(ws, ["src/billing/pricing.py"], limits)
    assert len(impact.file_reports) == 1
    report = impact.file_reports[0]
    assert any(f.rel_path == "src/billing/invoice.py" for f in report.direct_importers)
    assert any(f.rel_path == "src/billing/cli.py" for f in report.likely_affected_modules)
    assert any(t.rel_path == "tests/test_pricing.py" for t in report.probable_tests)

    rel_tests = find_related_tests_in_workspace(ws, "src/billing/invoice.py", limits)
    assert any(t.rel_path == "tests/invoice_test.py" for t in rel_tests.matches)

    sym_tests = find_related_tests_in_workspace(ws, "calculate_discount", limits)
    assert any(t.rel_path == "tests/test_pricing.py" for t in sym_tests.matches)


def test_limits_file_size_scan_count_result_count_and_duration(tmp_path: Path) -> None:
    ws_dir = tmp_path / "repo"
    ws_dir.mkdir()
    for i in range(6):
        (ws_dir / f"mod_{i}.py").write_text(
            "def target_fn():\n    return 1\n" + "target_fn()\n" * 3,
            encoding="utf-8",
        )
    (ws_dir / "huge.py").write_text("x = 1\n" * 200, encoding="utf-8")

    ws = WorkspaceConfig(id="lim", name="Lim", root_path=ws_dir.resolve())

    # File size & max_files & max_results
    limits = ScanLimits(max_files=4, max_file_bytes=300, max_results=3)
    sym = find_symbol_in_workspace(ws, "target_fn", limits)
    assert sym.truncated is True
    assert sym.returned_count == 3
    assert "max_files" in sym.limits_reached
    assert "max_results" in sym.limits_reached

    # File size limit warning on huge.py
    size_limits = ScanLimits(max_file_bytes=300)
    overview = get_workspace_overview(ws, size_limits)
    assert "max_file_bytes" in overview.limits_reached
    assert any("huge.py" in w for w in overview.warnings)

    # Duration limit (tiny positive duration)
    dur_limits = ScanLimits(max_scan_seconds=1e-9)
    dur_overview = get_workspace_overview(ws, dur_limits)
    assert "max_scan_seconds" in dur_overview.limits_reached


def test_partial_results_on_unreadable_malformed_and_invalid_paths(tmp_path: Path) -> None:
    ws_dir = tmp_path / "repo"
    ws_dir.mkdir()
    (ws_dir / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    (ws_dir / "ignored.py").write_text("x = 1\n", encoding="utf-8")
    (ws_dir / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (ws_dir / "good.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    (ws_dir / "broken.py").write_text("def oops(:\n    ok()\n", encoding="utf-8")
    (ws_dir / "notes.md").write_text("# readme\n", encoding="utf-8")

    unreadable = ws_dir / "locked.py"
    unreadable.write_text("def locked():\n    pass\n", encoding="utf-8")
    can_test_chmod = os.geteuid() != 0
    if can_test_chmod:
        os.chmod(unreadable, 0o000)

    try:
        ws = WorkspaceConfig(id="partial", name="Partial", root_path=ws_dir.resolve())
        res = analyze_workspace_changes(
            ws,
            [
                "good.py",
                "../escape.py",
                "missing.py",
                "ignored.py",
                ".env",
                "notes.md",
            ],
            ScanLimits(),
        )
        assert len(res.file_reports) == 1
        assert res.file_reports[0].rel_path == "good.py"
        statuses = {issue.path: issue.status for issue in res.per_file_issues}
        assert statuses["../escape.py"] == "invalid_path"
        assert statuses["missing.py"] == "missing"
        assert statuses["ignored.py"] == "ignored"
        assert statuses[".env"] == "sensitive"
        assert statuses["notes.md"] == "unsupported"
        assert any("broken.py" in w for w in res.warnings)
        if can_test_chmod:
            assert any("locked.py" in w for w in res.warnings)
    finally:
        if can_test_chmod:
            os.chmod(unreadable, 0o644)
