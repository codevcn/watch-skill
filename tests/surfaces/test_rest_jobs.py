"""The REST surface for durable background jobs and legacy-route removal."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from watch_skill.jobs import store
from watch_skill.surfaces.api.app import create_app


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


# --- jobs --------------------------------------------------------------------


def test_jobs_list_and_status_round_trip(client: TestClient) -> None:
    job = store.submit("watch", {"source": "x.mp4"})
    listing = client.get("/v1/jobs").json()
    assert any(row["job_id"] == job.job_id for row in listing["jobs"])

    detail = client.get(f"/v1/jobs/{job.job_id}").json()
    assert detail["state"] == "queued"
    assert detail["schema_version"] == 1

    with_events = client.get(f"/v1/jobs/{job.job_id}", params={"events": True}).json()
    assert with_events["events"][0]["kind"] == "submitted"


def test_cancelling_a_job_over_rest(client: TestClient) -> None:
    job = store.submit("watch", {"source": "x.mp4"})
    response = client.post(f"/v1/jobs/{job.job_id}/cancel")
    assert response.status_code == 200
    assert response.json()["state"] == "cancelled"


def test_an_unknown_job_is_a_structured_error(client: TestClient) -> None:
    response = client.get("/v1/jobs/job_nope")
    assert response.status_code >= 400
    body = response.json()
    detail = body.get("detail", body)
    assert detail.get("error") == "jobs.not_found"
    assert detail.get("fix")


def test_pruned_live_endpoints_return_404(client: TestClient) -> None:
    assert client.post("/v1/live", json={"target": "x.mp4"}).status_code == 404
    assert client.get("/v1/live").status_code == 404
    assert client.get("/v1/capture-capabilities").status_code == 404
