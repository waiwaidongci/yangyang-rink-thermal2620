"""Submeter restoration and shift closing.

A stream binds one approved model run (the seasonal forecast used as the
prior) to a window range.  Restoration always recomputes from current
readings, so a late or corrected reading recomputes the remaining windows.

Shift sheets partition the stream's windows.  The open sheet's settlement is
``sum(restored for its windows) + sum(carry for earlier sheets' windows)``.
Closing freezes that settlement and the restoration ("原数");

* later changes to frozen windows never alter a closed sheet,
* the per-window difference moves to the next open sheet (the carry), net of
  any adjustment already settled by intervening closed sheets,
* because the carry is recomputed as ``restored - frozen - settled``,
  repeating a retry or an unchanged correction books nothing new.
"""
from __future__ import annotations

from src.database import pool
from src.domain import shifts as carry_rules
from src.domain.restore import CoverageError, restore
from src.enums import Verdict
from src.errors import Problem
from src.models import audit, reviews, runs, submeters


def _forecast(conn, run):
    """Map slot -> forecast_kwh from an approved run's artifact."""
    if run is None:
        raise Problem(409, "run_missing", "The bound forecast run was not found.")
    review = reviews.retrieve(conn, run["id"])
    if review is None or review["verdict"] != Verdict.APPROVE:
        raise Problem(409, "forecast_not_approved", "The bound run has no approving review.")
    records = (run.get("report") or {}).get("artifact", {}).get("records") or []
    forecast = {
        int(record["slot"]): float(record["forecast_kwh"])
        for record in records
        if "slot" in record and "forecast_kwh" in record
    }
    if not forecast:
        raise Problem(409, "forecast_empty", "The bound run produced no forecast windows.")
    return forecast


def _stream(conn, stream_id, lock=False):
    stream = submeters.stream(conn, stream_id, lock=lock)
    if stream is None:
        raise Problem(404, "stream_missing", "Submeter stream was not found.")
    return stream


def _restore(conn, stream):
    forecast = _forecast(conn, runs.retrieve(conn, stream["run_id"]))
    scope = {
        slot: forecast[slot]
        for slot in range(stream["window_start"], stream["window_end"] + 1)
        if slot in forecast
    }
    if not scope:
        raise Problem(409, "forecast_missing", "The bound run does not cover this stream's windows.")
    readings = [
        {
            "reading_id": row["reading_id"],
            "start_slot": row["start_slot"],
            "end_slot": row["end_slot"],
            "total_kwh": float(row["total_kwh"]),
        }
        for row in submeters.readings(conn, stream["id"])
    ]
    try:
        return restore(scope, readings)
    except CoverageError as error:
        raise Problem(409, "forecast_coverage", str(error)) from None


def _require_balanced(result, action):
    if result["status"] != "balanced":
        raise Problem(
            409,
            "reading_conflict",
            "Readings disagree; shift closing is suspended for the conflicting intervals.",
            {"action_suspended": action, "conflicts": result["conflicts"]},
        )


def _restored(result):
    return {row["slot"]: row["restored_kwh"] for row in result["windows"]}


# -- carry accounting --------------------------------------------------------


def _settled(closed_sheets):
    """Per window: frozen value, sheet that froze it, and settled adjustment."""
    locked, carried, source = {}, {}, {}
    for sheet in sorted(closed_sheets, key=lambda row: (row["window_start"], row["created_at"], str(row["id"]))):
        for window in sheet["locked_windows"] or []:
            slot = int(window["slot"])
            locked[slot] = float(window["restored_kwh"])
            source.setdefault(slot, sheet["id"])
        for entry in sheet["carry"] or []:
            # Only carry booked on the sheet that froze the window (or a later
            # one) settles it; an earlier frozen sheet's carry settled its own
            # windows, not this one.
            slot = int(entry["slot"])
            if slot in locked:
                carried[slot] = carried.get(slot, 0.0) + float(entry["amount_kwh"])
    return locked, carried, source


def carry_for_open(closed_sheets, restored):
    """Carry the open sheet must show for frozen windows.

    For every window frozen on an earlier sheet: current restoration minus
    the frozen value minus everything settled so far.  Within tolerance the
    window is square and no entry is produced, so a retry or an unchanged
    correction books nothing new.
    """
    locked, carried, source = _settled(closed_sheets)
    entries = []
    for slot in sorted(locked):
        if slot not in restored:
            continue
        amount = round(float(restored[slot]) - locked[slot] - carried.get(slot, 0.0), 6)
        if abs(amount) <= carry_rules.TOLERANCE_KWH:
            continue
        entries.append(
            {
                "source_sheet_id": str(source[slot]),
                "slot": slot,
                "amount_kwh": amount,
                "locked_kwh": round(locked[slot], 6),
                "restored_kwh": round(float(restored[slot]), 6),
            }
        )
    return entries


def _same_carry(left, right):
    def keyed(rows):
        return {
            (row["slot"], row["source_sheet_id"]): round(float(row["amount_kwh"]), 6)
            for row in rows or []
        }

    return keyed(left) == keyed(right)


def _sync_open_carry(conn, stream, restored):
    """Refresh the open sheet's carry after readings changed (idempotent)."""
    sheets = submeters.sheets(conn, stream["id"])
    closed = [row for row in sheets if row["state"] == "closed"]
    open_sheet = next((row for row in sheets if row["state"] == "open"), None)
    if open_sheet is None:
        return
    carry = carry_for_open(closed, restored)
    if not _same_carry(open_sheet["carry"], carry):
        submeters.save_carry(conn, open_sheet["id"], carry)


def _sheet_view(sheet, pending=None):
    return {
        "id": sheet["id"],
        "stream_id": sheet["stream_id"],
        "window_start": sheet["window_start"],
        "window_end": sheet["window_end"],
        "state": sheet["state"],
        "settlement_kwh": sheet["settlement_kwh"],
        "created_at": sheet["created_at"],
        "closed_at": sheet["closed_at"],
        "locked_windows": [
            {
                "slot": int(row["slot"]),
                "forecast_kwh": float(row["forecast_kwh"]),
                "restored_kwh": float(row["restored_kwh"]),
            }
            for row in sorted(sheet["locked_windows"] or [], key=lambda row: int(row["slot"]))
        ],
        "carry": [
            {
                "source_sheet_id": row["source_sheet_id"],
                "slot": int(row["slot"]),
                "amount_kwh": float(row["amount_kwh"]),
                "locked_kwh": float(row["locked_kwh"]),
                "restored_kwh": float(row["restored_kwh"]),
            }
            for row in sorted(sheet["carry"] or [], key=lambda row: int(row["slot"]))
        ],
        "pending_carry": pending or [],
    }


# -- streams -----------------------------------------------------------------


def create_stream(data, actor_id):
    with pool.connection() as conn:
        run = runs.retrieve(conn, data.run_id)
        if run is None:
            raise Problem(404, "run_missing", "The forecast run was not found.")
        forecast = _forecast(conn, run)
        absent = [slot for slot in range(data.window_start, data.window_end + 1) if slot not in forecast]
        if absent:
            raise Problem(
                422,
                "forecast_coverage",
                "The approved forecast does not cover windows: " + ", ".join(str(slot) for slot in absent[:12]),
            )
        item, created = submeters.insert_stream(
            conn, data.name, data.run_id, data.window_start, data.window_end, actor_id
        )
        if (item["run_id"], item["window_start"], item["window_end"]) != (
            data.run_id,
            data.window_start,
            data.window_end,
        ):
            raise Problem(409, "stream_name_conflict", "That stream name already binds other settings.")
        if created:
            audit.record(conn, actor_id, "stream.created", item["id"], {"run_id": str(data.run_id)})
    return item


def list_streams(limit, offset):
    with pool.connection() as conn:
        return submeters.streams(conn, limit, offset)


def put_reading(stream_id, data, actor_id):
    with pool.connection() as conn:
        stream = _stream(conn, stream_id, lock=True)
        forecast = _forecast(conn, runs.retrieve(conn, stream["run_id"]))
        outside = [
            slot
            for slot in range(data.start_slot, data.end_slot + 1)
            if slot not in forecast or not (stream["window_start"] <= slot <= stream["window_end"])
        ]
        if outside:
            raise Problem(
                422,
                "reading_outside_scope",
                "The reading covers windows outside the approved forecast or stream range: "
                + ", ".join(str(slot) for slot in outside[:12]),
            )
        existing = submeters.reading(conn, stream_id, data.reading_id)
        item = submeters.upsert_reading(conn, stream_id, data, actor_id)
        audit.record(
            conn,
            actor_id,
            "reading.corrected" if existing else "reading.added",
            stream_id,
            {"reading_id": data.reading_id},
        )
        result = _restore(conn, stream)
        if result["status"] == "balanced":
            _sync_open_carry(conn, stream, _restored(result))
    return item


def delete_reading(stream_id, reading_id, actor_id):
    with pool.connection() as conn:
        stream = _stream(conn, stream_id, lock=True)
        removed = submeters.delete_reading(conn, stream_id, reading_id)
        if removed is None:
            raise Problem(404, "reading_missing", "That reading is not recorded on this stream.")
        audit.record(conn, actor_id, "reading.withdrawn", stream_id, {"reading_id": reading_id})
        result = _restore(conn, stream)
        if result["status"] == "balanced":
            _sync_open_carry(conn, stream, _restored(result))
    return None


def restoration(stream_id):
    with pool.connection() as conn:
        stream = _stream(conn, stream_id)
        result = _restore(conn, stream)
        sheets = submeters.sheets(conn, stream["id"])
        closed = [row for row in sheets if row["state"] == "closed"]
        pending = carry_for_open(closed, _restored(result)) if result["status"] == "balanced" else []
    return {
        "stream_id": stream["id"],
        "name": stream["name"],
        "run_id": stream["run_id"],
        "window_start": stream["window_start"],
        "window_end": stream["window_end"],
        **{
            key: result[key]
            for key in (
                "forecast_windows",
                "status",
                "window_lower_kwh",
                "window_upper_kwh",
                "objective_sq_error",
                "window_total_kwh",
                "windows",
                "segments",
                "conflicts",
            )
        },
        "carry_pending": pending,
    }


# -- shift sheets ------------------------------------------------------------


def list_sheets(stream_id):
    with pool.connection() as conn:
        stream = _stream(conn, stream_id)
        result = _restore(conn, stream)
        sheets = submeters.sheets(conn, stream["id"])
        closed = [row for row in sheets if row["state"] == "closed"]
        live = carry_for_open(closed, _restored(result)) if result["status"] == "balanced" else None
        views = []
        for sheet in sheets:
            if sheet["state"] == "open" and live is not None:
                views.append(_sheet_view({**sheet, "carry": live}))
            else:
                views.append(_sheet_view(sheet))
        return {"stream_id": stream_id, "sheets": views}


def open_sheet(stream_id, data, actor_id):
    with pool.connection() as conn:
        stream = _stream(conn, stream_id, lock=True)
        sheets = submeters.sheets(conn, stream["id"])
        if not (stream["window_start"] <= data.window_start <= data.window_end <= stream["window_end"]):
            raise Problem(422, "sheet_outside_stream", "The sheet window must lie inside the stream range.")
        for sheet in sheets:
            if data.window_start <= sheet["window_end"] and sheet["window_start"] <= data.window_end:
                raise Problem(409, "sheet_overlap", "Shift sheet windows must not overlap.")
        if any(sheet["state"] == "open" for sheet in sheets):
            raise Problem(409, "sheet_already_open", "Close the open sheet before opening another.")
        result = _restore(conn, stream)
        _require_balanced(result, "open_sheet")
        restored = _restored(result)
        missing = [slot for slot in range(data.window_start, data.window_end + 1) if slot not in restored]
        if missing:
            raise Problem(
                409,
                "forecast_coverage",
                "The sheet window is not fully covered by the approved forecast: "
                + ", ".join(str(slot) for slot in missing[:12]),
            )
        closed = [row for row in sheets if row["state"] == "closed"]
        carry = carry_for_open(closed, restored)
        sheet = submeters.insert_sheet(conn, stream_id, data.window_start, data.window_end, carry, actor_id)
        audit.record(conn, actor_id, "sheet.opened", sheet["id"], {"stream_id": str(stream_id)})
        return _sheet_view(sheet)


def close_sheet(stream_id, sheet_id, actor_id):
    with pool.connection() as conn:
        stream = _stream(conn, stream_id)
        sheet = submeters.sheet(conn, sheet_id, lock=True)
        if sheet is None or sheet["stream_id"] != stream["id"]:
            raise Problem(404, "sheet_missing", "Shift sheet was not found for this stream.")
        if sheet["state"] != "open":
            raise Problem(409, "sheet_closed", "This shift sheet is already closed.")
        current = submeters.open_sheet(conn, stream_id)
        if current is None or current["id"] != sheet_id:
            raise Problem(409, "sheet_not_current", "Only the earliest open sheet may be closed.")
        result = _restore(conn, stream)
        _require_balanced(result, "close_sheet")
        restored = _restored(result)
        closed = [row for row in submeters.sheets(conn, stream["id"]) if row["state"] == "closed"]
        carry = carry_for_open(closed, restored)
        locked = [
            {
                "slot": row["slot"],
                "forecast_kwh": row["forecast_kwh"],
                "restored_kwh": restored[row["slot"]],
            }
            for row in result["windows"]
            if sheet["window_start"] <= row["slot"] <= sheet["window_end"]
        ]
        settlement = carry_rules.settlement(locked, carry)
        submeters.close_sheet(conn, sheet_id, locked, settlement, carry, actor_id)
        audit.record(
            conn,
            actor_id,
            "sheet.closed",
            sheet_id,
            {"window_start": sheet["window_start"], "window_end": sheet["window_end"], "carry": len(carry)},
        )
        closed_sheet = submeters.sheet(conn, sheet_id)
    return {
        "sheet": _sheet_view(closed_sheet),
        "status": "closed",
        "balanced_segments": sum(1 for segment in result["segments"] if segment["balanced"]),
        "window_total_kwh": result["window_total_kwh"],
    }
