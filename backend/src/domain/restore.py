"""Restore per-window electricity usage from overlapping submeter readings.

The submeter stopped recording.  An approved seasonal forecast supplies a
prior value ``f`` for every window.  Each reading states the electricity
metered over an inclusive span of windows; spans may overlap.  Restoration
picks per-window values ``x`` that

* satisfy every reading exactly (``sum(x[start..end]) == total``),
* stay inside the physical measurement range,
* minimise ``sum((x - f) ** 2)``.

That is a bounded equality-constrained least-squares problem, solved here
with an exact active-set method for the convex quadratic programme.  The
module also finds irreducible groups of contradictory readings so shift
closing can be suspended with the offending intervals named.
"""
from __future__ import annotations

import numpy as np
from scipy.optimize import linprog

WINDOW_LOWER_KWH = 0.0
WINDOW_UPPER_KWH = 400.0
MAX_CONFLICT_GROUPS = 20
_DIGITS = 9
_EPS = 1e-9


class CoverageError(ValueError):
    """A reading refers to a window the approved forecast does not cover."""

    def __init__(self, missing_slots):
        self.missing_slots = sorted(missing_slots)
        super().__init__(
            "The approved forecast does not cover window(s): "
            + ", ".join(str(slot) for slot in self.missing_slots[:12])
        )


def _least_norm(matrix, rhs):
    if matrix.shape[0] == 0:
        return np.zeros(matrix.shape[1])
    delta, *_ = np.linalg.lstsq(matrix, rhs, rcond=None)
    return delta


def _feasible(rows, totals):
    """True when {rows x = totals, 0 <= x <= 400} has a solution."""
    if rows.shape[0] == 0:
        return True
    bounds = [(WINDOW_LOWER_KWH, WINDOW_UPPER_KWH)] * rows.shape[1]
    result = linprog(np.zeros(rows.shape[1]), A_eq=rows, b_eq=totals, bounds=bounds, method="highs")
    return bool(result.status == 0)


def solve_allocation(rows, totals, prior):
    """Minimise ``||x - prior||^2`` subject to ``rows x = totals`` and bounds.

    Active-set method.  Problems are tiny (one shift of windows), so this is
    exact, deterministic under degeneracy and free of the convergence
    failures a general non-linear solver shows on rank-deficient equalities.

    Returns ``(x, status)`` with status ``optimal``, ``infeasible`` or
    ``failed``.
    """
    n = len(prior)
    lower = np.full(n, WINDOW_LOWER_KWH)
    upper = np.full(n, WINDOW_UPPER_KWH)
    if rows.shape[0] == 0:
        return np.clip(prior, lower, upper), "optimal"
    if not _feasible(rows, totals):
        return None, "infeasible"

    anchor = linprog(np.zeros(n), A_eq=rows, b_eq=totals, bounds=list(zip(lower, upper)), method="highs")
    x = np.asarray(anchor.x, dtype=float)
    fixed = np.zeros(n, dtype=bool)

    for _ in range(20_000):
        free = ~fixed
        columns = rows[:, free]
        if columns.shape[1] == 0:
            return (x, "optimal") if np.max(np.abs(rows @ x - totals)) <= 1e-7 else (None, "failed")
        rhs = totals - rows[:, fixed] @ x[fixed]
        # Closest point to the prior on the current equality manifold.
        target = prior[free] + _least_norm(columns, rhs - columns @ prior[free])
        step = target - x[free]

        alpha, blocker = 1.0, None
        for offset, index in enumerate(np.flatnonzero(free)):
            if step[offset] < -_EPS:
                ratio = (lower[index] - x[index]) / step[offset]
                if ratio < alpha - 1e-15:
                    alpha, blocker = max(ratio, 0.0), (index, "lower")
            elif step[offset] > _EPS:
                ratio = (upper[index] - x[index]) / step[offset]
                if ratio < alpha - 1e-15:
                    alpha, blocker = max(ratio, 0.0), (index, "upper")
        if blocker is not None:
            x[free] = x[free] + alpha * step
            index, side = blocker
            x[index] = lower[index] if side == "lower" else upper[index]
            fixed[index] = True
            continue

        x[free] = target
        for index in np.flatnonzero(free):
            if x[index] < lower[index]:
                x[index], fixed[index] = lower[index], True
            elif x[index] > upper[index]:
                x[index], fixed[index] = upper[index], True

        gradient = x - prior
        if free.any():
            multipliers, *_ = np.linalg.lstsq(columns.T, gradient[free], rcond=None)
        else:
            multipliers, *_ = np.linalg.lstsq(rows.T, gradient, rcond=None)
        reduced = gradient - rows.T @ multipliers

        violations = []
        for index in np.flatnonzero(fixed):
            if x[index] - lower[index] <= 1e-10 and reduced[index] < -1e-8:
                violations.append(index)
            elif upper[index] - x[index] <= 1e-10 and reduced[index] > 1e-8:
                violations.append(index)
        if not violations:
            return x, "optimal"
        fixed[min(violations)] = False

    return x, "failed"


def _spans(forecast_slots, readings):
    """Build the interval matrix, rejecting readings outside forecast cover."""
    position = {slot: index for index, slot in enumerate(forecast_slots)}
    missing, rows = set(), []
    for reading in readings:
        start, end = int(reading["start_slot"]), int(reading["end_slot"])
        if start > end:
            raise CoverageError([start])
        absent = [slot for slot in range(start, end + 1) if slot not in position]
        if absent:
            missing.update(absent)
            continue
        row = np.zeros(len(forecast_slots))
        for slot in range(start, end + 1):
            row[position[slot]] = 1.0
        rows.append(row)
    if missing:
        raise CoverageError(missing)
    return np.asarray(rows, dtype=float)


def _describe(reading):
    return {
        "reading_id": reading["reading_id"],
        "start_slot": int(reading["start_slot"]),
        "end_slot": int(reading["end_slot"]),
        "total_kwh": float(reading["total_kwh"]),
    }


def _duplicate_span(ordered):
    """Return the first pair of readings over the same span with different totals."""
    seen = {}
    for item in ordered:
        key = (int(item["start_slot"]), int(item["end_slot"]))
        previous = seen.get(key)
        if previous is not None and abs(float(previous["total_kwh"]) - float(item["total_kwh"])) > 1e-6:
            return [previous, item]
        seen.setdefault(key, item)
    return None


def _single_out_of_range(reading):
    span = int(reading["end_slot"]) - int(reading["start_slot"]) + 1
    total = float(reading["total_kwh"])
    return total > span * WINDOW_UPPER_KWH or total < span * WINDOW_LOWER_KWH


def find_conflicts(rows, totals, readings):
    """Return irreducible groups of readings that cannot all be true.

    A deletion filter drops constraints one at a time while the subset stays
    infeasible; what remains fails together although removing any member
    restores feasibility.  Reported groups are then removed so an
    independent second contradiction is also surfaced.
    """
    conflicts = []
    if rows.shape[0] == 0 or _feasible(rows, totals):
        return conflicts
    remaining = list(range(len(readings)))
    while remaining and not _feasible(rows[remaining], totals[remaining]):
        subset = list(remaining)
        for candidate in list(subset):
            trial = [index for index in subset if index != candidate]
            if not _feasible(rows[trial], totals[trial]):
                subset = trial
        members = [readings[index] for index in subset]
        range_only = len(members) == 1 and _single_out_of_range(members[0])
        conflicts.append(
            {
                "reason": "measurement_range_exceeded" if range_only else "inconsistent_readings",
                "window_start": min(int(item["start_slot"]) for item in members),
                "window_end": max(int(item["end_slot"]) for item in members),
                "readings": [_describe(item) for item in members],
            }
        )
        remaining = [index for index in remaining if index not in subset]
        if len(conflicts) >= MAX_CONFLICT_GROUPS:
            break
    return conflicts


def restore(forecast, readings):
    """Restore per-window usage for one submeter stream.

    ``forecast`` maps ``slot -> forecast_kwh`` from an approved run.
    ``readings`` is a list of mappings with ``reading_id``, ``start_slot``,
    ``end_slot`` and ``total_kwh``.  Each reading's interval must lie inside
    the forecast's windows; ``CoverageError`` names those that do not.
    """
    slots = sorted(int(slot) for slot in forecast)
    if not slots:
        raise CoverageError([])
    prior = np.asarray([float(forecast[slot]) for slot in slots], dtype=float)
    prior = np.clip(prior, WINDOW_LOWER_KWH, WINDOW_UPPER_KWH)
    ordered = sorted(
        readings,
        key=lambda item: (int(item["start_slot"]), int(item["end_slot"]), str(item["reading_id"])),
    )
    duplicate = _duplicate_span(ordered)
    if duplicate:
        # Two readings over the same span with different totals cannot both
        # hold; data-entry duplicates with equal totals are harmless.
        result = {
            "window_start": slots[0],
            "window_end": slots[-1],
            "forecast_windows": len(slots),
            "window_lower_kwh": WINDOW_LOWER_KWH,
            "window_upper_kwh": WINDOW_UPPER_KWH,
            "status": "conflict",
            "objective_sq_error": 0.0,
            "window_total_kwh": 0.0,
            "windows": [],
            "segments": [],
            "conflicts": [
                {
                    "reason": "inconsistent_readings",
                    "window_start": int(duplicate[0]["start_slot"]),
                    "window_end": int(duplicate[0]["end_slot"]),
                    "readings": [_describe(item) for item in duplicate],
                }
            ],
        }
        return result
    rows = _spans(slots, ordered)
    totals = np.asarray([float(item["total_kwh"]) for item in ordered], dtype=float)

    result = {
        "window_start": slots[0],
        "window_end": slots[-1],
        "forecast_windows": len(slots),
        "window_lower_kwh": WINDOW_LOWER_KWH,
        "window_upper_kwh": WINDOW_UPPER_KWH,
        "status": "balanced",
        "objective_sq_error": 0.0,
        "window_total_kwh": 0.0,
        "windows": [],
        "segments": [],
        "conflicts": [],
    }

    conflicts = find_conflicts(rows, totals, ordered) if ordered else []
    if conflicts:
        result["status"] = "conflict"
        result["conflicts"] = conflicts
        return result

    values, status = solve_allocation(rows, totals, prior)
    if values is None:
        result["status"] = "conflict"
        result["conflicts"] = [
            {
                "reason": "measurement_range_exceeded",
                "window_start": slots[0],
                "window_end": slots[-1],
                "readings": [_describe(item) for item in ordered],
            }
        ]
        return result
    assert status == "optimal"

    for index, slot in enumerate(slots):
        result["windows"].append(
            {
                "slot": slot,
                "forecast_kwh": round(float(prior[index]), _DIGITS),
                "restored_kwh": round(float(values[index]), _DIGITS),
            }
        )
    for row_index, item in enumerate(ordered):
        achieved = float(values @ rows[row_index])
        residual = float(achieved - totals[row_index])
        result["segments"].append(
            {
                **_describe(item),
                "restored_kwh": round(achieved, _DIGITS),
                "residual_kwh": round(residual, _DIGITS),
                "balanced": abs(residual) <= 1e-6,
            }
        )
    result["objective_sq_error"] = round(float(np.sum((values - prior) ** 2)), _DIGITS)
    result["window_total_kwh"] = round(float(np.sum(values)), _DIGITS)
    return result
