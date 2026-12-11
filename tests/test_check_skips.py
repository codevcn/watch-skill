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


def test_r2_bare_summary_multiplicity_and_malformed_reports(tmp_path: Path, capsys) -> None:
    # 1. Exact bare `pytest -q -rs` format with grouped SKIPPED [n] counts (multiplicity sum == 11).
    bare_report = (
        "=========================== short test summary info ===========================\r\n"
        "SKIPPED [1] tests\\health\\test_ffmpeg_bootstrap.py:24: POSIX permission bits\r\n"
        "SKIPPED [5] tests\\integrations\\test_adapters.py:10: extra not installed\r\n"
        "SKIPPED [1] tests\\bench\\test_provider_bench.py:79: fixtures not generated\r\n"
        "SKIPPED [4] tests\\integration\\test_real_asr.py:50: real-model ASR gate\r\n"
        "1577 passed, 11 skipped, 1 warning in 470.94s (0:07:50)\r\n"
    )
    p_bare = tmp_path / "bare_utf8_crlf.log"
    p_bare.write_bytes(bare_report.encode("utf-8-sig"))
    assert check_skips.main(["check_skips.py", str(p_bare)]) == 0
    out = capsys.readouterr().out
    assert "skips reported: 11" in out

    # Also test same report in UTF-16LE with BOM.
    p_u16 = tmp_path / "bare_utf16.log"
    p_u16.write_bytes(bare_report.encode("utf-16"))
    assert check_skips.main(["check_skips.py", str(p_u16)]) == 0

    # 2. Grouped multiplicity mismatch (summary says 4, SKIPPED [1] accounts only 1) -> must fail.
    bad_mult = (
        "SKIPPED [1] tests\\integration\\test_real_asr.py:50: real-model ASR gate\n"
        "10 passed, 4 skipped in 2.50s\n"
    )
    p_mult = tmp_path / "bad_mult.log"
    p_mult.write_text(bad_mult, encoding="utf-8")
    assert check_skips.main(["check_skips.py", str(p_mult)]) == 1

    # 3. Missing, empty, or malformed report lacking pytest summary banner -> must fail closed.
    assert check_skips.main(["check_skips.py", str(tmp_path / "does_not_exist.log")]) == 1
    p_empty = tmp_path / "empty.log"
    p_empty.write_text("", encoding="utf-8")
    assert check_skips.main(["check_skips.py", str(p_empty)]) == 1
    p_malformed = tmp_path / "malformed.log"
    p_malformed.write_text("...... [100%]\ntruncated output without summary\n", encoding="utf-8")
    assert check_skips.main(["check_skips.py", str(p_malformed)]) == 1

    # 4. Zero-skip bare summary succeeds cleanly.
    p_zero = tmp_path / "zero_skip.log"
    p_zero.write_text("42 passed in 3.10s\n", encoding="utf-8")
    assert check_skips.main(["check_skips.py", str(p_zero)]) == 0
