from collections.abc import Callable

from fastapi import FastAPI
from fastapi.testclient import TestClient

from alpha_desk.domain import RunStatus


def test_status_json_before_any_run(client: TestClient) -> None:
    assert client.get("/api/collect/status").json() == {
        "running": [],
        "jobs": [
            {
                "job": "cleanup",
                "status": None,
                "started_at": None,
                "finished_at": None,
                "row_count": None,
            }
        ],
    }


def test_status_json_shows_last_run_and_running(
    app: FastAPI, client: TestClient, add_run: Callable[..., None]
) -> None:
    add_run(RunStatus.SUCCESS, row_count=1)
    add_run(RunStatus.FAILED, row_count=2)
    lock = app.state.scheduler._locks["cleanup"]
    assert lock.acquire(blocking=False)
    try:
        body = client.get("/api/collect/status").json()
    finally:
        lock.release()
    assert body == {
        "running": ["cleanup"],
        "jobs": [
            {
                "job": "cleanup",
                "status": "failed",
                "started_at": "2026-12-24T09:04:00+00:00",
                "finished_at": "2026-12-24T09:07:12+00:00",
                "row_count": 2,
            }
        ],
    }
