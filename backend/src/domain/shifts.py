"""Shift-sheet carry accounting.

Closed shift sheets keep the numbers that were closed ("原数").  When a late
or corrected reading changes a window that belongs to a closed sheet, the
per-window difference moves to the next open sheet.  Amounts already settled
for that window are subtracted, so repeating the same update -- or replaying
a request -- posts nothing new.
"""
from __future__ import annotations

TOLERANCE_KWH = 1e-6


def _as_float(value):
    return float(value)


def carry_deltas(locked, restored, settled, tolerance=TOLERANCE_KWH):
    """Differences still owed for windows frozen on a closed sheet.

    ``locked`` maps ``slot -> closed value``.  ``restored`` maps
    ``slot -> current restoration``.  ``settled`` maps ``slot -> amount
    already booked for that window on later sheets`` (positive when the
    correction increased usage).  A difference at or below ``tolerance`` is
    square and produces no entry, so replays and retries book nothing new.
    """
    entries = []
    for slot in sorted(locked):
        if slot not in restored:
            continue
        delta = round(
            _as_float(restored[slot]) - _as_float(locked[slot]) - _as_float(settled.get(slot, 0.0)),
            6,
        )
        if abs(delta) > tolerance:
            entries.append(
                {
                    "slot": int(slot),
                    "amount_kwh": delta,
                    "locked_kwh": round(_as_float(locked[slot]), 6),
                    "restored_kwh": round(_as_float(restored[slot]), 6),
                }
            )
    return entries


def settlement(windows, carry):
    """Net settlement for a sheet: restored windows plus carried corrections."""
    base = sum(_as_float(row["restored_kwh"]) for row in windows)
    adjustments = sum(_as_float(row["amount_kwh"]) for row in carry)
    return round(base + adjustments, 6)
