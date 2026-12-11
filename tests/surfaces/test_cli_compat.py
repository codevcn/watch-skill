"""CLI surface promises that migrating users and packagers depend on.

`--version` and `--detail` both exist for people arriving from somewhere
else: `--version` is what a packaging smoke test reaches for, and `--detail`
is claude-video's vocabulary, kept so an existing command runs here unchanged.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from watch_skill import __version__
from watch_skill.surfaces.cli.main import app

runner = CliRunner()


def test_version_flag_prints_the_package_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == __version__


def test_version_command_agrees_with_the_flag() -> None:
    assert runner.invoke(app, ["version"]).stdout == runner.invoke(app, ["--version"]).stdout


@pytest.mark.parametrize("preset", ["transcript", "efficient", "balanced", "token-burner"])
def test_detail_presets_are_accepted(preset: str) -> None:
    """Accepted means: not rejected as a bad value before any work starts.

    The run itself fails on the unreachable source, which is the point — we
    are asserting the argument parses, not that the network works.
    """
    result = runner.invoke(app, ["watch", "does-not-exist.mp4", "--detail", preset])
    assert "unknown --detail" not in result.stdout


def test_unknown_detail_preset_is_rejected_before_any_work() -> None:
    """Exit 2 is "you typed it wrong" — distinct from a runtime failure."""
    result = runner.invoke(app, ["watch", "does-not-exist.mp4", "--detail", "cinematic"])
    assert result.exit_code == 2
    # The diagnostic goes to stderr so stdout stays parseable for agents.
    assert "unknown --detail" in result.output
    assert "token-burner" in result.output


def _budget_for(argv: list[str], monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Run `watch` with the engine stubbed, returning the kwargs it received."""
    import watch_skill.watch as watch_mod

    seen: dict[str, object] = {}

    def fake_watch(source: str, **kwargs: object):
        seen.update(kwargs)
        raise SystemExit(0)

    monkeypatch.setattr(watch_mod, "watch", fake_watch)
    runner.invoke(app, argv)
    return seen


def test_explicit_max_frames_beats_the_preset(monkeypatch: pytest.MonkeyPatch) -> None:
    """--detail sets a budget; --max-frames is the user being specific."""
    seen = _budget_for(["watch", "x.mp4", "--detail", "efficient", "--max-frames", "7"], monkeypatch)
    assert seen["max_frames"] == 7


def test_balanced_sets_a_frame_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _budget_for(["watch", "x.mp4", "--detail", "balanced"], monkeypatch)
    assert seen["max_frames"] == 32
    assert seen["transcript_only"] is False


def test_transcript_preset_skips_frames_entirely(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _budget_for(["watch", "x.mp4", "--detail", "transcript"], monkeypatch)
    assert seen["transcript_only"] is True


def test_cli_v2_video_tools_json_parity(
    sample_video: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from watch_skill.config import reset_settings

    monkeypatch.setenv("WATCHSKILL_OCR_ENABLED", "false")
    monkeypatch.setenv("WATCHSKILL_LOCAL_WHISPER_ENABLED", "false")
    reset_settings()

    # Watch two videos via SDK so CLI tests exercise pure read/summary/compare commands.
    import watch_skill

    r1 = watch_skill.watch_video(str(sample_video), max_frames=4, transcript_only=False)
    from watch_skill.index import index_watch_result

    vid1 = index_watch_result(r1, describe_scenes=False)
    clip2 = tmp_path / "second.mp4"
    clip2.write_bytes(sample_video.read_bytes() + b"\x00")
    r2 = watch_skill.watch_video(str(clip2), max_frames=4, transcript_only=False)
    vid2 = index_watch_result(r2, describe_scenes=False)

    info_res = runner.invoke(app, ["info", vid1, "--json"])
    assert info_res.exit_code == 0, info_res.output
    info_payload = json.loads(info_res.stdout)
    assert info_payload["ok"] is True
    assert info_payload["data"]["video_id"] == vid1

    tl1 = runner.invoke(app, ["timeline", vid1, "--modality", "frame", "--limit", "2", "--json"])
    assert tl1.exit_code == 0, tl1.output
    tl1_payload = json.loads(tl1.stdout)
    assert tl1_payload["data"]["returned"] == 2
    assert tl1_payload["data"]["has_more"] is True
    tl2 = runner.invoke(
        app,
        ["timeline", vid1, "--modality", "frame", "--limit", "2",
         "--cursor", tl1_payload["data"]["next_cursor"], "--json"],
    )
    assert tl2.exit_code == 0, tl2.output
    assert json.loads(tl2.stdout)["ok"] is True

    sum_res = runner.invoke(app, ["summarize", vid1, "--detail", "brief", "--json"])
    assert sum_res.exit_code == 0, sum_res.output
    sum_payload = json.loads(sum_res.stdout)
    assert sum_payload["data"]["analysis_mode"] == "offline_index"

    cmp_res = runner.invoke(app, ["compare", vid1, vid2, "--criteria", "duration", "--json"])
    assert cmp_res.exit_code == 0, cmp_res.output

    # Canonical SDK watch_video automatically indexes and populates video_id.
    assert r1.video_id == vid1
    direct_info = watch_skill.get_video_info(r1.video_id)
    assert direct_info["video_id"] == vid1

    # CLI watch --json emits valid single-JSON envelope without corrupting Frame fields.
    cli_w = runner.invoke(
        app, ["watch", str(sample_video), "--no-ocr", "--no-whisper", "--max-frames", "2", "--json"]
    )
    assert cli_w.exit_code == 0, cli_w.output
    cli_payload = json.loads(cli_w.stdout)
    assert cli_payload["ok"] is True
    assert cli_payload["video_id"]
    cmp_payload = json.loads(cmp_res.stdout)
    assert cmp_payload["data"]["video_ids"] == [vid1, vid2]

    err_res = runner.invoke(app, ["info", "missing-id", "--json"])
    assert err_res.exit_code == 1
    err_payload = json.loads(err_res.stdout)
    assert err_payload["ok"] is False
    assert err_payload["error"]["code"] == "index.video_not_found"
