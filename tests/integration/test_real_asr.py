"""Real faster-whisper recognition — the proof a fixture backend cannot give.

Everything here runs an actual model. The regular suite proves *transport*:
that audio bytes flow, that timestamps line up, that events appear before EOF.
None of that says a word was recognised correctly, and reporting it as though
it did would be the exact overstatement this file exists to prevent.

Opt in with ``WATCHSKILL_TEST_REAL_ASR=1``. Skipped otherwise, and skipped
without the model already cached — a test suite that silently downloads half a
gigabyte is not one anybody can trust to be offline.

Setup:

    python scripts/make_speech_fixture.py --out tests/fixtures/speech
    WATCHSKILL_TEST_REAL_ASR=1 pytest tests/integration/test_real_asr.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_SRC = str(REPO_ROOT / "src")

pytestmark = [
    pytest.mark.real_model,
    pytest.mark.skipif(
        not os.environ.get("WATCHSKILL_TEST_REAL_ASR"),
        reason="real-model ASR gate; set WATCHSKILL_TEST_REAL_ASR=1 to run "
        "(see docs/testing.md)",
    ),
]

# Synthetic speech is a *clean* recognition problem. A model that cannot manage
# this is broken; one that manages it is not thereby proven on real recordings.
# The threshold is set to catch breakage, not to certify accuracy.
MAX_WER = 0.20


def _model_is_cached(size: str = "tiny") -> bool:
    """Whether the weights are already on disk. Never triggers a download."""
    home = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface"))
    hub = home / "hub" if home.name != "hub" else home
    return (hub / f"models--Systran--faster-whisper-{size}").is_dir()


requires_model = pytest.mark.skipif(
    not _model_is_cached(),
    reason="faster-whisper-tiny is not cached; run "
    "`python -c \"from faster_whisper import WhisperModel; "
    "WhisperModel('tiny')\"` once with network access first",
)


@pytest.fixture(scope="module")
def speech_fixture(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """Synthesize the rights-clear speech fixture with a known transcript."""
    pytest.importorskip("faster_whisper")
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    from make_speech_fixture import build  # noqa: PLC0415

    out_dir = tmp_path_factory.mktemp("speech fixture")
    try:
        manifest = build(out_dir)
    except SystemExit as exc:
        pytest.skip(f"no system text-to-speech voice: {exc}")
    manifest["path"] = out_dir / manifest["audio"]
    return manifest


# --- recognition accuracy -----------------------------------------------------


@requires_model
def test_real_whisper_recognises_the_reference_transcript(
    speech_fixture: dict, record_property
) -> None:
    """The headline measurement, recorded so the report can quote it."""
    from benchmarks.asr_accuracy import measure

    result = measure(speech_fixture["path"], speech_fixture["reference_text"])
    payload = result.to_dict()
    record_property("asr_accuracy", json.dumps(payload))
    print("\n" + json.dumps(payload, indent=2))

    assert result.wer <= MAX_WER, (
        f"WER {result.wer:.3f} exceeds {MAX_WER} on clean synthetic speech; "
        f"heard {result.hypothesis!r}"
    )
    assert result.reference_words > 10, "the fixture is too short to be a test"
    assert result.language == "en"


@requires_model
def test_recognition_keeps_up_with_real_time(speech_fixture: dict) -> None:
    """A live transcriber slower than the audio falls behind forever."""
    from benchmarks.asr_accuracy import measure

    result = measure(speech_fixture["path"], speech_fixture["reference_text"])
    assert result.realtime_factor < 1.0, (
        f"transcription ran at {result.realtime_factor:.2f}x realtime — a live "
        "session would fall further behind every second"
    )


@requires_model
def test_segments_carry_usable_timestamps(speech_fixture: dict) -> None:
    """Timestamps are half the point: an answer without one cannot be cited."""
    from faster_whisper import WhisperModel

    model = WhisperModel("tiny", device="cpu", compute_type="int8")
    segments = list(model.transcribe(
        str(speech_fixture["path"]), beam_size=1, word_timestamps=True
    )[0])
    assert segments, "no segments produced"
    for segment in segments:
        assert segment.end > segment.start
        assert segment.start >= 0
    for earlier, later in zip(segments, segments[1:], strict=False):
        assert later.start >= earlier.start, "segments are out of order"

    duration = float(speech_fixture["utterances"][-1]["start"]) + 6.0
    assert segments[-1].end <= duration, "a timestamp ran past the audio"

    words = [w for s in segments for w in (s.words or [])]
    assert words, "word timestamps were requested but none came back"
    assert all(w.end >= w.start for w in words)


# --- network isolation --------------------------------------------------------


@requires_model
def test_real_asr_sends_nothing_over_the_network(speech_fixture: dict) -> None:
    """Local means local. A recogniser that phones home is not local-first."""
    import socket

    from watch_skill.transcribe.local import transcribe_local

    calls: list = []
    original = socket.socket.connect

    def guard(self, address):  # noqa: ANN001
        calls.append(address)
        raise AssertionError(f"outbound connection attempted: {address!r}")

    socket.socket.connect = guard
    try:
        transcript = transcribe_local(speech_fixture["path"], model_size="tiny")
    finally:
        socket.socket.connect = original

    assert calls == [], f"the local ASR path made {len(calls)} outbound calls"
    assert transcript.segments and transcript.formatted().strip()
