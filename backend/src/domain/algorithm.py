"""Fit daily-seasonal Holt–Winters trends and compare with a seasonal naïve baseline."""
import numpy as np
from statsmodels.tsa.holtwinters import ExponentialSmoothing

from src.domain.numeric import matrix, number


PERIOD = 12


def fit(load):
    return ExponentialSmoothing(load, trend="add", damped_trend=True, seasonal="add", seasonal_periods=PERIOD).fit()


def evaluate(rows, params):
    values = matrix(rows, ["load_kwh"]).ravel()
    if not np.any(values):
        raise ValueError("At least one thermal load reading must be positive.")
    history, actual = values[:-PERIOD], values[-PERIOD:]
    estimate = np.maximum(fit(history).forecast(PERIOD), 0)
    baseline = history[-PERIOD:]
    weights = np.maximum(actual, 1.0)
    forecast = np.maximum(fit(values).forecast(params.horizon), 0)
    cutoff = float(np.quantile(values, 0.35))
    return {
        "metrics": {"holdout_mape": number(np.mean(np.abs(estimate - actual) / weights)),
                    "naive_mape": number(np.mean(np.abs(baseline - actual) / weights))},
        "diagnostics": {"seasonal_slots": PERIOD, "holdout_actual_kwh": list(map(number, actual)),
                        "holdout_estimated_kwh": list(map(number, estimate)), "window_cutoff_kwh": number(cutoff)},
        "records": [
            {"id": f"future-{offset:02}", "slot": rows[-1]["slot"] + offset, "forecast_kwh": number(value),
             "review": bool(value <= cutoff)}
            for offset, value in enumerate(forecast, 1)
        ],
    }
