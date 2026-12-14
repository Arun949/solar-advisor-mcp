"""Load (consumption) forecast in kW per 15-min slot.

M1: typical SME profiles scaled to the site's daily kWh, or "same weekday last week"
from a CSV of past readings. M2 adds a LightGBM model that must beat this baseline.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from advisor.models import LoadProfile, day_slots

# Relative hourly shape (24 values, any scale) of a typical weekday for each kind of business.
HOURLY_SHAPES: dict[str, list[float]] = {
    # Machines 07:30-17:30, lunch dip, small night base load.
    "workshop": [2, 2, 2, 2, 2, 2, 4, 9, 10, 10, 10, 9, 6, 9, 10, 10, 9, 6, 3, 2, 2, 2, 2, 2],
    # Shop open 09:00-19:00 with lighting and HVAC, fridges at night.
    "shop": [3, 3, 3, 3, 3, 3, 3, 4, 7, 9, 9, 9, 9, 9, 9, 9, 9, 9, 8, 5, 3, 3, 3, 3],
    "office": [2, 2, 2, 2, 2, 2, 3, 6, 9, 10, 10, 9, 8, 9, 10, 9, 8, 6, 3, 2, 2, 2, 2, 2],
    # Cold storage: high base load, peaks in the warm afternoon.
    "cold_storage": [7, 7, 7, 7, 7, 7, 7, 8, 8, 9, 9, 10, 10, 10, 10, 10, 9, 9, 8, 8, 8, 7, 7, 7],
    # Farm: milking around 06:00 and 18:00, ventilation daytime.
    "farm": [3, 3, 3, 3, 4, 7, 9, 7, 5, 5, 5, 5, 5, 5, 5, 5, 6, 8, 9, 6, 4, 3, 3, 3],
}
WEEKEND_FACTOR = {"workshop": 0.25, "shop": 0.9, "office": 0.2, "cold_storage": 0.95, "farm": 1.0}


def profile_load(profile: LoadProfile, daily_load_kwh: float, day: date) -> pd.Series:
    """Synthetic load: the profile's hourly shape, scaled so a weekday sums to `daily_load_kwh`."""
    idx = day_slots(day)
    shape = np.array(HOURLY_SHAPES[profile], dtype=float)
    weekday_kwh = daily_load_kwh * (WEEKEND_FACTOR[profile] if day.weekday() >= 5 else 1.0)
    hourly_kw = shape / shape.sum() * weekday_kwh  # kWh per hour == average kW in that hour
    kw = np.array([hourly_kw[ts.hour] for ts in idx])
    return pd.Series(kw, index=idx, name="load_kw")


def read_load_csv(path: str | Path) -> pd.Series:
    """Read past load: columns `timestamp` (ISO, local or with offset) and `load_kw`."""
    df = pd.read_csv(path)
    ts = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert("Europe/Paris")
    s = pd.Series(df["load_kw"].astype(float).to_numpy(), index=ts, name="load_kw").sort_index()
    return s.resample("15min").mean().interpolate(limit=4)


def last_week_load(history: pd.Series, day: date) -> pd.Series:
    """Baseline forecast: same weekday one week earlier, matched by local clock time."""
    ref = history[history.index.date == day - timedelta(days=7)]
    if ref.empty:
        raise ValueError(f"No load history for {day - timedelta(days=7)} (needed for the last-week baseline)")
    by_clock = ref.groupby(ref.index.strftime("%H:%M")).mean()
    idx = day_slots(day)
    kw = [float(by_clock.get(ts.strftime("%H:%M"), np.nan)) for ts in idx]
    return pd.Series(kw, index=idx, name="load_kw").interpolate().bfill().ffill()
