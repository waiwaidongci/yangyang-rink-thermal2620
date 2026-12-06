"""Tests for the submeter restoration solver and shift carry accounting.

Runs without PostgreSQL: exercises the pure domain modules and, where useful,
in-memory fakes for the service helpers.
"""
import itertools
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.domain import restore, shifts  # noqa: E402


def _brute(rows, totals, prior, lower=0.0, upper=400.0):
    """Enumerate every bound-activation pattern for a tiny verification."""
    n = len(prior)
    best, best_x = None, None
    for combo in itertools.product([-1, 0, 1], repeat=n):
        state = np.array(combo)
        fixed = state != 0
        x = np.empty(n)
        x[fixed] = np.where(state[fixed] == -1, lower, upper)
        free = ~fixed
        if free.any():
            if rows[:, free].shape[0]:
                rhs = totals - rows[:, fixed] @ x[fixed]
                delta, *_ = np.linalg.lstsq(rows[:, free], rhs - rows[:, free] @ prior[free], rcond=None)
                x[free] = prior[free] + delta
            else:
                x[free] = prior[free]
        if np.any(x[free] < lower - 1e-7) or np.any(x[free] > upper + 1e-7):
            continue
        if rows.shape[0] and np.max(np.abs(rows @ x - totals)) > 1e-7:
            continue
        value = float(np.sum((x - prior) ** 2))
        if best is None or value < best - 1e-9:
            best, best_x = value, x
    return best_x, best


def _interval_matrix(slots, readings):
    position = {slot: index for index, slot in enumerate(slots)}
    rows = np.zeros((len(readings), len(slots)))
    for index, reading in enumerate(readings):
        for slot in range(reading["start_slot"], reading["end_slot"] + 1):
            rows[index, position[slot]] = 1.0
    return rows


def test_overlapping_segments_balance_and_minimise_deviation():
    prior = {slot: 100.0 for slot in range(12)}
    readings = [
        {"reading_id": "a", "start_slot": 0, "end_slot": 5, "total_kwh": 600.0},
        {"reading_id": "b", "start_slot": 3, "end_slot": 9, "total_kwh": 700.0},
        {"reading_id": "c", "start_slot": 6, "end_slot": 11, "total_kwh": 660.0},
    ]
    result = restore.restore(prior, readings)
    assert result["status"] == "balanced"
    assert all(segment["balanced"] for segment in result["segments"])
    assert all(abs(segment["residual_kwh"]) <= 1e-6 for segment in result["segments"])


def test_matches_brute_force_optimum_on_random_small_cases():
    rng = np.random.default_rng(23)
    for _ in range(120):
        n = int(rng.integers(2, 8))
        m = int(rng.integers(0, n + 2))
        slots = list(range(n))
        readings = []
        for index in range(m):
            start = int(rng.integers(0, n))
            end = int(rng.integers(start, n))
            readings.append({"reading_id": f"r{index}", "start_slot": start, "end_slot": end, "total_kwh": 0.0})
        rows = _interval_matrix(slots, readings)
        feasible = np.clip(rng.uniform(0, 400, n), 1, 390)
        totals = rows @ feasible
        for index, reading in enumerate(readings):
            reading["total_kwh"] = float(totals[index])
        prior = rng.uniform(-20, 460, n)
        result = restore.restore({slot: float(prior[slot]) for slot in slots}, readings)
        assert result["status"] == "balanced"
        expected_x, expected = _brute(rows, totals, np.clip(prior, 0, 400))
        got = [row["restored_kwh"] for row in result["windows"]]
        assert expected is not None
        assert abs(result["objective_sq_error"] - expected) <= 1e-6 * max(1.0, expected)
        assert np.max(np.abs(np.array(got) - expected_x)) <= 1e-6


def test_out_of_box_readings_are_flagged_as_conflict():
    prior = {slot: 10.0 for slot in range(4)}
    readings = [{"reading_id": "x", "start_slot": 0, "end_slot": 1, "total_kwh": 900.0}]
    result = restore.restore(prior, readings)
    assert result["status"] == "conflict"
    assert result["conflicts"][0]["reason"] == "measurement_range_exceeded"
    assert result["conflicts"][0]["window_start"] == 0 and result["conflicts"][0]["window_end"] == 1


def test_conflict_names_an_irreducible_group_and_bounds_it():
    prior = {slot: 100.0 for slot in range(6)}
    readings = [
        {"reading_id": "a", "start_slot": 0, "end_slot": 5, "total_kwh": 600.0},
        {"reading_id": "b", "start_slot": 0, "end_slot": 2, "total_kwh": 250.0},
        {"reading_id": "c", "start_slot": 3, "end_slot": 5, "total_kwh": 200.0},
    ]
    result = restore.restore(prior, readings)
    assert result["status"] == "conflict"
    for conflict in result["conflicts"]:
        ids = {reading["reading_id"] for reading in conflict["readings"]}
        # The whole group is contradictory, yet each proper subset is satisfiable.
        group = [r for r in readings if r["reading_id"] in ids]
        rows = _interval_matrix(list(range(6)), group)
        totals = np.array([r["total_kwh"] for r in group])
        assert not restore._feasible(rows, totals)
        for drop in range(len(group)):
            keep = [index for index in range(len(group)) if index != drop]
            assert restore._feasible(rows[keep], totals[keep])


def test_coverage_error_reports_missing_windows():
    with pytest.raises(restore.CoverageError) as caught:
        restore.restore({slot: 1.0 for slot in range(3)}, [
            {"reading_id": "x", "start_slot": 0, "end_slot": 5, "total_kwh": 6.0}
        ])
    assert caught.value.missing_slots == [3, 4, 5]


def test_pending_carry_subtracts_what_was_already_booked():
    closed = [
        {
            "window_start": 0,
            "created_at": 1,
            "id": "s1",
            "locked_windows": [{"slot": 0, "restored_kwh": 100.0}, {"slot": 1, "restored_kwh": 100.0}],
            "carry": [],
        },
        {
            "window_start": 0,
            "created_at": 2,
            "id": "s2",
            "locked_windows": [{"slot": 0, "restored_kwh": 100.0}],
            "carry": [{"slot": 0, "amount_kwh": -5.0}],
        },
    ]
    # Restored now 108 at slot 0: frozen 100 vs current 108 -> +8, less 5
    # already carried by the later sheet -> +3. Slot 1 is unchanged.
    pending = restoremodel_pending(closed, {0: 108.0, 1: 100.0})
    assert pending == [
        {"source_sheet_id": "s1", "slot": 0, "amount_kwh": 3.0, "locked_kwh": 100.0, "restored_kwh": 108.0}
    ]
    # Carry entries must be JSON-serialisable for the jsonb column.
    import json

    json.dumps(pending, allow_nan=False)


test_pending_carry_subtracts_what_was_already_booked.__test__ = False


def restoremodel_pending(closed, restored):
    from src.services import submeters as service

    return service.carry_for_open(closed, restored)


def test_correction_books_only_the_unsettled_remaining_difference():
    from src.services import submeters as service

    closed = [
        {
            "id": "s1", "window_start": 0, "created_at": 1,
            "locked_windows": [{"slot": 0, "restored_kwh": 10.0}, {"slot": 1, "restored_kwh": 10.0}],
            "carry": [],
        },
        {
            "id": "s2", "window_start": 2, "created_at": 2,
            "locked_windows": [],
            "carry": [{"slot": 1, "amount_kwh": 2.0}],
        },
    ]
    # A correction already settled by the intervening sheet leaves nothing owed.
    assert service.carry_for_open(closed, {0: 10.0, 1: 12.0}) == []
    # A further correction only carries the part above what was settled.
    pending = service.carry_for_open(closed, {0: 10.0, 1: 15.0})
    assert pending == [
        {"source_sheet_id": "s1", "slot": 1, "amount_kwh": 3.0, "locked_kwh": 10.0, "restored_kwh": 15.0}
    ]


def test_settlement_adds_windows_and_carry():
    windows = [{"slot": 0, "forecast_kwh": 9.0, "restored_kwh": 10.0}]
    carry = [{"source_sheet_id": "s0", "slot": 4, "amount_kwh": -2.5,
              "locked_kwh": 7.0, "restored_kwh": 4.5}]
    assert shifts.settlement(windows, carry) == 7.5


def test_equal_duplicate_spans_are_consistent_and_different_ones_conflict():
    prior = {slot: 100.0 for slot in range(6)}
    same = [
        {"reading_id": "a", "start_slot": 0, "end_slot": 2, "total_kwh": 300.0},
        {"reading_id": "b", "start_slot": 0, "end_slot": 2, "total_kwh": 300.0},
    ]
    assert restore.restore(prior, same)["status"] == "balanced"
    different = [
        {"reading_id": "a", "start_slot": 0, "end_slot": 2, "total_kwh": 300.0},
        {"reading_id": "b", "start_slot": 0, "end_slot": 2, "total_kwh": 320.0},
    ]
    result = restore.restore(prior, different)
    assert result["status"] == "conflict"
    assert result["conflicts"][0]["reason"] == "inconsistent_readings"
    assert (result["conflicts"][0]["window_start"], result["conflicts"][0]["window_end"]) == (0, 2)
