"""Regression tests for scripts/check_skips.py encoding & skip reconciliation."""

from __future__ import annotations

from pathlib import Path

from scripts import check_skips


def test_check_skips_parses_utf16le_powershell_reports(tmp_path: Path) -> None:
    report = (
        "=========================== short test summary info ===========================\n"
        "SKIPPED [1] tests\\health\\test_ffmpeg_bootstrap.py:24: POSIX permission bits\n"
        "================= 10 passed, 1 skipped in 1.23s ==================\n"
    )
    p = tmp_path / "pwsh_utf16.log"
    p.write_bytes(report.encode("utf-16"))
    assert check_skips.main(["check_skips.py", str(p)]) == 0


def test_check_skips_fails_on_summary_line_mismatch(tmp_path: Path) -> None:
    # Summary says 5 skipped, but report lacks -rs SKIPPED detail lines -> must fail!
    report = "================= 10 passed, 5 skipped in 1.23s ==================\n"
    p = tmp_path / "missing_rs.log"
    p.write_text(report, encoding="utf-8")
    assert check_skips.main(["check_skips.py", str(p)]) == 1


def test_check_skips_rejects_unexplained_and_legacy_skip_reasons(tmp_path: Path) -> None:
    report = (
        "SKIPPED [1] tests\\foo.py:1: python -m build is unavailable here\n"
        "================= 10 passed, 1 skipped in 1.23s ==================\n"
    )
    p = tmp_path / "unexpected.log"
    p.write_text(report, encoding="utf-8")
    assert check_skips.main(["check_skips.py", str(p)]) == 1

    stale = (
        "SKIPPED [1] tests\\foo.py:1: gdigrab window capture is implemented for Windows only\n"
        "================= 10 passed, 1 skipped in 1.23s ==================\n"
    )
    p2 = tmp_path / "stale.log"
    p2.write_text(stale, encoding="utf-8")
    assert check_skips.main(["check_skips.py", str(p2)]) == 1
