"""End-to-end tests against a live stack (PostgreSQL + Redis + API).

Run with ``RINK_E2E_DATABASE=1 pytest tests/test_submeter_e2e.py`` after
``docker compose up``.  They use the three seeded demo accounts.
"""
import os
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BASE = os.getenv("RINK_E2E_BASE_URL", "http://127.0.0.1:18243")
PASSWORD = os.getenv("RINK_E2E_PASSWORD", "Local-rink-2026!")

pytestmark = pytest.mark.skipif(
    os.getenv("RINK_E2E_DATABASE") != "1",
    reason="needs the live PostgreSQL stack (RINK_E2E_DATABASE=1)",
)


def _token(client, username):
    response = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _forecast_run(client, analyst, reviewer, name):
    """Upload a small series, run it, and approve the result."""
    rows = [{"id": f"w-{slot}", "slot": slot, "load_kwh": 60.0 + slot} for slot in range(60)]
    ingested = client.post(
        "/api/resurface-loads", json={"name": name, "rows": rows}, headers=_auth(analyst)
    )
    assert ingested.status_code in (201, 200), ingested.text
    dataset_id = ingested.json()["id"]
    submitted = client.post(
        "/api/runs", json={"dataset_id": dataset_id, "parameters": {"horizon": 12}},
        headers={**_auth(analyst), "Idempotency-Key": name},
    )
    assert submitted.status_code == 202, submitted.text
    run_id = submitted.json()["id"]
    for _ in range(60):
        detail = client.get(f"/api/runs/{run_id}", headers=_auth(analyst)).json()
        if detail["state"] in ("succeeded", "failed"):
            break
        import time

        time.sleep(0.2)
    assert detail["state"] == "succeeded", detail
    review = client.put(
        f"/api/runs/{run_id}/review", json={"verdict": "approve", "note": "Forecast approved for restoration."},
        headers=_auth(reviewer),
    )
    assert review.status_code == 200, review.text
    return run_id


def test_restore_close_and_carry_pipeline(wired_stack=None):
    with httpx.Client(base_url=BASE, timeout=10) as client:
        analyst = _token(client, "analyst")
        reviewer = _token(client, "reviewer")
        reader = _token(client, "reader")
        run_id = _forecast_run(client, analyst, reviewer, f"submeter-e2e-{os.getpid()}")
        # The approved run forecasts the windows after the observed series.
        start, end = 60, 71

        created = client.post(
            "/api/submeters",
            json={"name": f"bay2-submeter-{os.getpid()}", "run_id": run_id, "window_start": start, "window_end": end},
            headers=_auth(analyst),
        )
        assert created.status_code == 201, created.text
        stream_id = created.json()["id"]

        reading = client.put(
            f"/api/submeters/{stream_id}/readings",
            json={"reading_id": "span-a", "start_slot": 60, "end_slot": 65, "total_kwh": 900.0},
            headers=_auth(analyst),
        )
        assert reading.status_code == 200, reading.text
        restored = client.get(f"/api/submeters/{stream_id}/restoration", headers=_auth(reader))
        assert restored.status_code == 200, restored.text
        body = restored.json()
        assert body["status"] == "balanced"
        assert body["segments"][0]["balanced"]
        assert abs(sum(row["restored_kwh"] for row in body["windows"][0:6]) - 900.0) < 1e-5

        sheet = client.post(
            f"/api/submeters/{stream_id}/sheets", json={"window_start": start, "window_end": start + 5},
            headers=_auth(analyst),
        ).json()
        closed = client.post(
            f"/api/submeters/{stream_id}/sheets/{sheet['id']}/close", headers=_auth(reviewer)
        )
        assert closed.status_code == 200, closed.text
        original = closed.json()["sheet"]["locked_windows"]

        # A late correction recomputes windows but leaves the closed numbers alone.
        corrected = client.put(
            f"/api/submeters/{stream_id}/readings",
            json={"reading_id": "span-a", "start_slot": 60, "end_slot": 65, "total_kwh": 960.0},
            headers=_auth(analyst),
        )
        assert corrected.status_code == 200, corrected.text
        assert client.get(f"/api/submeters/{stream_id}/sheets", headers=_auth(reader)).json()["sheets"][0][
            "locked_windows"
        ] == original
        pending = client.get(f"/api/submeters/{stream_id}/restoration", headers=_auth(reader)).json()[
            "carry_pending"
        ]
        assert pending and abs(sum(row["amount_kwh"] for row in pending) - 60.0) < 1e-6

        next_sheet = client.post(
            f"/api/submeters/{stream_id}/sheets", json={"window_start": start + 6, "window_end": end},
            headers=_auth(analyst),
        ).json()
        assert next_sheet["carry"] and abs(sum(row["amount_kwh"] for row in next_sheet["carry"]) - 60.0) < 1e-6

        # Contradictory readings suspend the next close with the intervals named.
        conflict = client.put(
            f"/api/submeters/{stream_id}/readings",
            json={"reading_id": "span-b", "start_slot": 66, "end_slot": 71, "total_kwh": 50000.0},
            headers=_auth(analyst),
        )
        assert conflict.status_code == 200, conflict.text
        blocked = client.post(
            f"/api/submeters/{stream_id}/sheets/{next_sheet['id']}/close", headers=_auth(reviewer)
        )
        assert blocked.status_code == 409
        payload = blocked.json()
        assert payload["code"] == "reading_conflict"
        assert payload["conflicts"]
