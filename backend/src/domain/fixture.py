"""Generate the deterministic synthetic observation batch."""
import numpy as np


def observation(i, rng):
    angle = 2 * np.pi * i / 12
    load = 61 + 0.22 * i + 13 * np.sin(angle) + 5 * np.cos(2 * angle) + rng.normal(0, 0.82)
    return {"slot": i, "load_kwh": load}


def sample_rows():
    rng = np.random.default_rng(564)
    rows = []
    for i in range(180):
        measurements = observation(i, rng)
        values = {key: value.item() if isinstance(value, np.generic) else value for key, value in measurements.items()}
        rows.append({"id": f"rink-th-{i + 1:03d}", **values})
    return rows
