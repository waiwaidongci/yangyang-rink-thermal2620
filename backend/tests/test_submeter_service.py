"""Service-level tests with an in-memory repository.

No PostgreSQL needed: ``pool.connection`` is patched with a tiny context
manager while the model functions are redirected to a dictionary store that
honours the same contract (unique stream names, one open sheet per stream,
closed sheets immutable).  The real service and domain code runs unchanged.
"""
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.models import reviews, runs, submeters  # noqa: E402
from src.services import submeters as service  # noqa: E402


class Store:
    def __init__(self):
        self.stream_items = {}
        self.reading_items = {}
        self.sheet_items = {}
        self.runs = {}
        self.reviews = {}

    # -- runs ---------------------------------------------------------------
    def run(self, run_id, slots):
        self.runs[run_id] = {
            "id": run_id,
            "report": {"artifact": {"records": [
                {"id": f"future-{slot:02}", "slot": slot, "forecast_kwh": 100.0, "review": False}
                for slot in slots
            ]}},
        }
        self.reviews[run_id] = {"run_id": run_id, "verdict": "approve"}
        return run_id

    # -- streams ------------------------------------------------------------
    def insert_stream(self, conn, name, run_id, window_start, window_end, actor_id):
        if name in self.stream_items:
            return self.stream_items[name], False
        item = {"id": uuid4(), "name": name, "run_id": run_id,
                "window_start": window_start, "window_end": window_end, "created_at": 0}
        self.stream_items[name] = item
        return item, True

    def stream(self, conn, stream_id, lock=False):
        for item in self.stream_items.values():
            if item["id"] == stream_id:
                return item
        return None

    def streams(self, conn, limit, offset):
        return list(self.stream_items.values())[offset:offset + limit]

    # -- readings -----------------------------------------------------------
    def readings(self, conn, stream_id):
        return [dict(row) for row in self.reading_items.get(stream_id, {}).values()]

    def reading(self, conn, stream_id, reading_id):
        return self.reading_items.get(stream_id, {}).get(reading_id)

    def delete_reading(self, conn, stream_id, reading_id):
        store = self.reading_items.get(stream_id, {})
        if reading_id not in store:
            return None
        return store.pop(reading_id)

    def upsert_reading(self, conn, stream_id, data, actor_id):
        row = {"id": uuid4(), "reading_id": data.reading_id, "start_slot": data.start_slot,
               "end_slot": data.end_slot, "total_kwh": data.total_kwh, "updated_at": 0}
        self.reading_items.setdefault(stream_id, {})[data.reading_id] = row
        return row

    # -- sheets -------------------------------------------------------------
    def sheets(self, conn, stream_id):
        rows = [row for row in self.sheet_items.values() if row["stream_id"] == stream_id]
        return [dict(row) for row in sorted(rows, key=lambda row: (row["window_start"], row["created_at"]))]

    def sheet(self, conn, sheet_id, lock=False):
        return self.sheet_items.get(sheet_id)

    def open_sheet(self, conn, stream_id, lock=False):
        for row in self.sheet_items.values():
            if row["stream_id"] == stream_id and row["state"] == "open":
                return dict(row)
        return None

    def insert_sheet(self, conn, stream_id, window_start, window_end, carry, actor_id):
        item = {"id": uuid4(), "stream_id": stream_id, "window_start": window_start,
                "window_end": window_end, "state": "open", "settlement_kwh": None,
                "locked_windows": [], "carry": [dict(row) for row in carry],
                "created_at": len(self.sheet_items), "closed_at": None}
        self.sheet_items[item["id"]] = item
        return dict(item)

    def save_carry(self, conn, sheet_id, carry):
        self.sheet_items[sheet_id]["carry"] = [dict(row) for row in carry]
        return {"id": sheet_id}

    def close_sheet(self, conn, sheet_id, locked_windows, settlement, carry, actor_id):
        self.sheet_items[sheet_id].update(
            state="closed", locked_windows=[dict(row) for row in locked_windows],
            carry=[dict(row) for row in carry],
            settlement_kwh=settlement, closed_at=len(self.sheet_items),
        )
        return {"id": sheet_id}


@contextmanager
def fake_connection():
    yield SimpleNamespace(execute=lambda *args, **kwargs: None)


@pytest.fixture
def wired(monkeypatch):
    store = Store()
    monkeypatch.setattr(service, "pool", SimpleNamespace(connection=fake_connection))
    monkeypatch.setattr(submeters, "insert_stream", store.insert_stream)
    monkeypatch.setattr(submeters, "stream", store.stream)
    monkeypatch.setattr(submeters, "streams", store.streams)
    monkeypatch.setattr(submeters, "readings", store.readings)
    monkeypatch.setattr(submeters, "reading", store.reading)
    monkeypatch.setattr(submeters, "delete_reading", store.delete_reading)
    monkeypatch.setattr(submeters, "upsert_reading", store.upsert_reading)
    monkeypatch.setattr(submeters, "sheets", store.sheets)
    monkeypatch.setattr(submeters, "sheet", store.sheet)
    monkeypatch.setattr(submeters, "open_sheet", store.open_sheet)
    monkeypatch.setattr(submeters, "insert_sheet", store.insert_sheet)
    monkeypatch.setattr(submeters, "save_carry", store.save_carry)
    monkeypatch.setattr(submeters, "close_sheet", store.close_sheet)
    monkeypatch.setattr(runs, "retrieve", lambda conn, run_id, lock=False: store.runs.get(run_id))
    monkeypatch.setattr(reviews, "retrieve", lambda conn, run_id: store.reviews.get(run_id))
    monkeypatch.setattr(service, "audit", SimpleNamespace(record=lambda *args, **kwargs: None))
    return store


def _stream(store, slots):
    run_id = store.run(uuid4(), slots)
    data = SimpleNamespace(name="bay2-east", run_id=run_id,
                           window_start=slots[0], window_end=slots[-1])
    return service.create_stream(data, None), run_id


def test_late_reading_recomputes_remaining_windows(wired):
    stream, _ = _stream(wired, list(range(8)))
    service.put_reading(stream["id"], SimpleNamespace(
        reading_id="a", start_slot=0, end_slot=3, total_kwh=400.0), None)
    first = service.restoration(stream["id"])
    assert first["status"] == "balanced"
    assert [round(row["restored_kwh"], 4) for row in first["windows"][0:4]] == [100.0] * 4

    # A late single-window reading pins that window; neighbours move.
    service.put_reading(stream["id"], SimpleNamespace(
        reading_id="late", start_slot=3, end_slot=3, total_kwh=120.0), None)
    second = service.restoration(stream["id"])
    assert second["windows"][3]["restored_kwh"] == 120.0
    assert abs(sum(row["restored_kwh"] for row in second["windows"][0:4]) - 400.0) < 1e-6


def test_correction_recomputes_like_a_late_reading(wired):
    stream, _ = _stream(wired, list(range(6)))
    service.put_reading(stream["id"], SimpleNamespace(
        reading_id="a", start_slot=0, end_slot=5, total_kwh=600.0), None)
    service.put_reading(stream["id"], SimpleNamespace(
        reading_id="a", start_slot=0, end_slot=5, total_kwh=660.0), None)
    result = service.restoration(stream["id"])
    assert abs(sum(row["restored_kwh"] for row in result["windows"]) - 660.0) < 1e-6
    assert all(row["restored_kwh"] == 110.0 for row in result["windows"])


def test_close_freezes_and_late_correction_carries_to_next_sheet(wired):
    stream, _ = _stream(wired, list(range(10)))
    no_readings = service.restoration(stream["id"])
    assert no_readings["windows"][0]["restored_kwh"] == 100.0

    first = service.open_sheet(stream["id"], SimpleNamespace(window_start=0, window_end=4), None)
    closed = service.close_sheet(stream["id"], first["id"], None)
    assert closed["sheet"]["state"] == "closed"
    assert closed["sheet"]["settlement_kwh"] == 500.0

    # A late reading makes window 2 actually 130 instead of 100.
    service.put_reading(stream["id"], SimpleNamespace(
        reading_id="late", start_slot=2, end_slot=2, total_kwh=130.0), None)
    closed_numbers = service.list_sheets(stream["id"])["sheets"][0]
    assert closed_numbers["locked_windows"][2]["restored_kwh"] == 100.0
    pending = service.restoration(stream["id"])["carry_pending"]
    assert pending[0]["slot"] == 2 and pending[0]["amount_kwh"] == 30.0

    second = service.open_sheet(stream["id"], SimpleNamespace(window_start=5, window_end=9), None)
    assert second["carry"][0]["slot"] == 2 and second["carry"][0]["amount_kwh"] == 30.0
    second_closed = service.close_sheet(stream["id"], second["id"], None)
    assert second_closed["sheet"]["settlement_kwh"] == 500.0 + 30.0


def test_retry_and_unchanged_correction_do_not_double_book(wired):
    stream, _ = _stream(wired, list(range(8)))
    first = service.open_sheet(stream["id"], SimpleNamespace(window_start=0, window_end=3), None)
    service.close_sheet(stream["id"], first["id"], None)
    service.put_reading(stream["id"], SimpleNamespace(
        reading_id="late", start_slot=1, end_slot=1, total_kwh=40.0), None)

    second = service.open_sheet(stream["id"], SimpleNamespace(window_start=4, window_end=7), None)
    # Frozen window 1 was 100, now restored to 40 -> -60; windows 0 and 2 stay 100.
    assert second["carry"] == [{
        "source_sheet_id": str(first["id"]), "slot": 1, "amount_kwh": -60.0,
        "locked_kwh": 100.0, "restored_kwh": 40.0,
    }]
    before = service.restoration(stream["id"])["carry_pending"]
    service.put_reading(stream["id"], SimpleNamespace(  # identical retry
        reading_id="late", start_slot=1, end_slot=1, total_kwh=40.0), None)
    after = service.restoration(stream["id"])["carry_pending"]
    assert before == after


def test_withdrawn_reading_recomputes_remaining_windows(wired):
    stream, _ = _stream(wired, list(range(6)))
    service.put_reading(stream["id"], SimpleNamespace(
        reading_id="a", start_slot=0, end_slot=3, total_kwh=520.0), None)
    pinned = service.restoration(stream["id"])
    assert abs(sum(row["restored_kwh"] for row in pinned["windows"][0:4]) - 520.0) < 1e-6
    service.delete_reading(stream["id"], "a", None)
    plain = service.restoration(stream["id"])
    assert all(row["restored_kwh"] == 100.0 for row in plain["windows"])


def test_reading_outside_forecast_is_rejected(wired):
    from src.errors import Problem

    stream, _ = _stream(wired, list(range(6)))
    with pytest.raises(Problem) as caught:
        service.put_reading(stream["id"], SimpleNamespace(
            reading_id="far", start_slot=0, end_slot=20, total_kwh=2000.0), None)
    assert caught.value.code == "reading_outside_scope"


def test_conflict_suspends_opening_and_closing(wired):
    stream, _ = _stream(wired, list(range(6)))
    service.put_reading(stream["id"], SimpleNamespace(
        reading_id="a", start_slot=0, end_slot=5, total_kwh=600.0), None)
    service.put_reading(stream["id"], SimpleNamespace(
        reading_id="b", start_slot=0, end_slot=2, total_kwh=280.0), None)
    service.put_reading(stream["id"], SimpleNamespace(
        reading_id="c", start_slot=3, end_slot=5, total_kwh=280.0), None)
    result = service.restoration(stream["id"])
    assert result["status"] == "conflict"
    conflict = result["conflicts"][0]
    assert (conflict["window_start"], conflict["window_end"]) == (0, 5)
    assert {row["reading_id"] for row in conflict["readings"]} == {"a", "b", "c"}
    from src.errors import Problem

    with pytest.raises(Problem) as caught:
        service.open_sheet(stream["id"], SimpleNamespace(window_start=0, window_end=5), None)
    assert caught.value.code == "reading_conflict"
    assert caught.value.extra["conflicts"]
