"""REST API surface: auth, error mapping, OpenAPI, and a full watch+ask flow."""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi", reason="api extra not installed")
pytest.importorskip("scenedetect", reason="perceive extra not installed")

from fastapi.testclient import TestClient  # noqa: E402

from watch_skill.config import reset_settings  # noqa: E402
from watch_skill.surfaces.api import create_app  # noqa: E402


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    # keyless, modelless test environment: no whisper download, no OCR pass
    monkeypatch.setenv("WATCHSKILL_LOCAL_WHISPER_ENABLED", "false")
    monkeypatch.setenv("WATCHSKILL_OCR_ENABLED", "false")
    reset_settings()
    return TestClient(create_app())


def test_health_is_open(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_openapi_spec_covers_every_operation(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    for expected in (
        "/health", "/v1/watch", "/v1/ask", "/v1/answer",
        "/v1/videos", "/v1/videos/compare", "/v1/videos/{video}",
        "/v1/videos/{video}/moment", "/v1/videos/{video}/timeline",
        "/v1/videos/{video}/summarize", "/v1/videos/{video}/freshness",
        "/v1/videos/{video}/viewer", "/v1/videos/{video}/chapters",
        "/v1/videos/{video}/bug-report", "/v1/videos/{video}/hook",
        "/v1/videos/{video}/lessons", "/v1/search", "/v1/batch",
        "/v1/library/synthesize", "/v1/library/overview",
        "/v1/stats", "/v1/plan", "/v1/jobs", "/v1/jobs/{job_id}",
        "/v1/jobs/{job_id}/cancel", "/v1/doctor",
    ):
        assert expected in paths, f"missing {expected} in OpenAPI spec"
    for removed in ("/v1/capture", "/v1/loops", "/v1/live", "/v1/verify", "/v1/capture-capabilities"):
        assert removed not in paths, f"removed route still exposed: {removed}"


def test_doctor_defaults_to_diagnostic_only(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from watch_skill.health.doctor import CheckResult, DoctorReport

    seen: dict[str, object] = {}

    def fake_run_doctor(*, fix: bool = False):
        seen["fix"] = fix
        return DoctorReport(checks=[CheckResult("ffmpeg", "ok", "present")])

    monkeypatch.setattr("watch_skill.health.doctor.run_doctor", fake_run_doctor)
    resp = client.post("/v1/doctor")
    assert resp.status_code == 200
    assert seen["fix"] is False


def test_bearer_auth_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHSKILL_API_BEARER_TOKEN", "s3cret")
    reset_settings()
    client = TestClient(create_app())
    assert client.get("/v1/videos").status_code == 401
    wrong = client.get("/v1/videos", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert wrong.json()["detail"]["error"] == "auth.invalid_token"
    right = client.get("/v1/videos", headers={"Authorization": "Bearer s3cret"})
    assert right.status_code == 200


def test_unknown_video_maps_to_404(client: TestClient) -> None:
    response = client.post("/v1/ask", json={"video": "no-such-id", "question": "?"})
    assert response.status_code == 404
    body = response.json()["detail"]
    assert body["error"].startswith("index.")
    assert body["fix"]


def test_removed_loop_and_live_routes_are_absent(client: TestClient) -> None:
    assert client.get("/v1/loops/nope").status_code == 404
    assert client.get("/v1/live").status_code == 404
    assert client.get("/v1/capture-capabilities").status_code == 404


def test_watch_then_ask_roundtrip(client: TestClient, sample_video: Path) -> None:
    watched = client.post(
        "/v1/watch",
        json={"source": str(sample_video), "budget": 8, "inline_frames": 1},
    )
    assert watched.status_code == 200, watched.text
    body = watched.json()
    video_id = body["video_id"]
    assert body["frames"], "watch must return frame descriptors"
    assert body["frames"][0].get("base64"), "first frame should be inlined"
    assert "# watch-skill: video report" in body["report"]

    listed = client.get("/v1/videos").json()
    assert any(v["id"] == video_id for v in listed)

    asked = client.post("/v1/ask", json={"video": video_id, "question": "what appears?"})
    assert asked.status_code == 200

    moment = client.get(
        f"/v1/videos/{video_id}/moment", params={"timestamp": "0:04", "window": 4}
    )
    assert moment.status_code == 200
    assert moment.json()["frames"]


def test_public_bind_without_token_refused() -> None:
    from watch_skill.errors import ConfigError
    from watch_skill.surfaces.api import serve

    with pytest.raises(ConfigError) as excinfo:
        serve(host="0.0.0.0", port=0)
    assert excinfo.value.code == "config.public_bind_no_token"


def test_v2_rest_parity_endpoints(client: TestClient, sample_video: Path, tmp_path: Path) -> None:
    w1 = client.post("/v1/watch", json={"source": str(sample_video), "budget": 6})
    assert w1.status_code == 200, w1.text
    vid1 = w1.json()["video_id"]

    second = tmp_path / "copy.mp4"
    second.write_bytes(sample_video.read_bytes() + b"\x00")
    w2 = client.post("/v1/watch", json={"source": str(second), "budget": 6})
    assert w2.status_code == 200, w2.text
    vid2 = w2.json()["video_id"]

    info = client.get(f"/v1/videos/{vid1}")
    assert info.status_code == 200
    assert info.json()["video_id"] == vid1

    tl = client.get(f"/v1/videos/{vid1}/timeline", params={"limit": 2})
    assert tl.status_code == 200
    assert tl.json()["returned"] == 2
    assert client.get(f"/v1/videos/{vid1}/timeline", params={"limit": 500}).status_code == 422

    sm = client.post(f"/v1/videos/{vid1}/summarize", json={"detail": "brief"})
    assert sm.status_code == 200
    assert sm.json()["detail"] == "brief"

    cmp_resp = client.post("/v1/videos/compare", json={"video_ids": [vid1, vid2]})
    assert cmp_resp.status_code == 200
    assert cmp_resp.json()["video_ids"] == [vid1, vid2]

    assert client.get(f"/v1/videos/{vid1}/chapters").status_code == 200
    assert client.get(f"/v1/videos/{vid1}/bug-report").status_code == 200
    assert client.post(f"/v1/videos/{vid1}/hook", json={"seconds": 10.0}).status_code == 200
    assert client.post(
        f"/v1/videos/{vid1}/viewer",
        json={"out_path": str(tmp_path / "viewer.html")},
    ).status_code == 200
    assert (tmp_path / "viewer.html").is_file()
    assert client.get("/v1/stats").status_code == 200
    lesson = client.post(
        f"/v1/videos/{vid1}/lessons",
        json={"question": "q", "wrong_answer": "wrong", "correction": "correct"},
    )
    assert lesson.status_code == 200
    batch_resp = client.post("/v1/batch", json={"sources": [str(sample_video)], "limit": 2})
    assert batch_resp.status_code == 200
