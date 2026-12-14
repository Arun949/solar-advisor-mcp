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


def read_meter_csv(path: str | Path) -> pd.DataFrame:
    """Read measured data: columns `timestamp`, `load_kw` and `pv_kw`, resampled to 15 min."""
    df = pd.read_csv(path)
    missing = {"timestamp", "load_kw", "pv_kw"} - set(df.columns)
    if missing:
        raise ValueError(f"CSV is missing columns: {', '.join(sorted(missing))}")
    ts = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert("Europe/Paris")
    out = pd.DataFrame({"load_kw": df["load_kw"].astype(float).to_numpy(),
                        "pv_kw": df["pv_kw"].astype(float).to_numpy()}, index=ts).sort_index()
    return out.resample("15min").mean().interpolate(limit=4)


def last_week_load(history: pd.Series, day: date) -> pd.Series:
    """Baseline forecast: same weekday one week earlier, matched by local clock time."""
    ref = history[history.index.date == day - timedelta(days=7)]
    if ref.empty:
        raise ValueError(f"No load history for {day - timedelta(days=7)} (needed for the last-week baseline)")
    by_clock = ref.groupby(ref.index.strftime("%H:%M")).mean()
    idx = day_slots(day)
    kw = [float(by_clock.get(ts.strftime("%H:%M"), np.nan)) for ts in idx]
    return pd.Series(kw, index=idx, name="load_kw").interpolate().bfill().ffill()


# ---------------------------------------------------------------------------
# M2: learned model, backtested against the last-week baseline
# ---------------------------------------------------------------------------

MIN_HISTORY_DAYS = 28
BACKTEST_DAYS = 14


def _fr_holidays(years):
    import holidays as hol

    return hol.country_holidays("FR", years=sorted(set(years)))


def _features(index: pd.DatetimeIndex, history: pd.Series) -> pd.DataFrame:
    """Features known the evening before: clock slot, weekday, holiday, same slot 7/14/21/28 days earlier."""
    hdays = _fr_holidays(index.year.tolist() + [index.year.min() - 1])
    lags = {}
    for k in (7, 14, 21, 28):
        shifted = history.copy()
        shifted.index = shifted.index + pd.Timedelta(days=k)
        lags[f"lag_{k}d"] = shifted.reindex(index).to_numpy()
    df = pd.DataFrame(lags, index=index)
    df["lag_mean"] = df[[f"lag_{k}d" for k in (7, 14, 21, 28)]].mean(axis=1)
    df["slot"] = index.hour * 4 + index.minute // 15
    df["weekday"] = index.weekday
    df["holiday"] = [d in hdays for d in index.date]
    return df


def _wape(actual: np.ndarray, pred: np.ndarray) -> float:
    """Weighted absolute percentage error: sum|error| / sum|actual|. Robust to zero-load slots."""
    denom = np.abs(actual).sum()
    return float(np.abs(actual - pred).sum() / denom) if denom > 0 else float("nan")


def fit_model(history: pd.Series, train_end: date):
    """Gradient-boosting model trained on every slot before `train_end`."""
    from sklearn.ensemble import HistGradientBoostingRegressor

    train_idx = history.index[(history.index.date < train_end)]
    X = _features(train_idx, history)
    y = history.reindex(train_idx).to_numpy()
    ok = ~np.isnan(y) & X["lag_7d"].notna().to_numpy()
    model = HistGradientBoostingRegressor(max_iter=200, learning_rate=0.08, categorical_features=["weekday"],
                                          random_state=0)
    return model.fit(X[ok], y[ok])


def predict(model, history: pd.Series, day: date) -> pd.Series:
    """Forecast `day` with a fitted model. Only uses lags of 7+ days, known the evening before."""
    idx = day_slots(day)
    return pd.Series(np.clip(model.predict(_features(idx, history)), 0, None), index=idx, name="load_kw")


def backtest(history: pd.Series, days: int = BACKTEST_DAYS) -> dict:
    """Hold out the last `days` full days: train once on what came before, score model vs baseline."""
    all_days = sorted(set(history.dropna().index.date))
    test_days = all_days[-days:]
    model = fit_model(history, test_days[0])
    actual, base, pred = [], [], []
    for d in test_days:
        a = history.reindex(day_slots(d)).to_numpy()
        if np.isnan(a).any():
            continue
        actual.append(a)
        base.append(last_week_load(history, d).to_numpy())
        pred.append(predict(model, history, d).to_numpy())
    if not actual:
        raise ValueError("Not enough complete days to backtest")
    a, b, m = (np.concatenate(x) for x in (actual, base, pred))
    return {"days": len(actual), "wape_baseline": round(_wape(a, b), 4), "wape_model": round(_wape(a, m), 4)}


def forecast_load(history: pd.Series, day: date) -> tuple[pd.Series, dict]:
    """Best available forecast for `day` from history: the model if it beat the baseline in backtest.

    Returns the forecast and a report saying which method was used and why.
    """
    n_days = len(set(history.dropna().index.date))
    if n_days < MIN_HISTORY_DAYS + BACKTEST_DAYS:
        fc = last_week_load(history, day)
        return fc, {"method": "last_week", "reason": f"only {n_days} days of history; the model needs "
                                                     f"{MIN_HISTORY_DAYS + BACKTEST_DAYS}"}
    scores = backtest(history)
    if scores["wape_model"] < scores["wape_baseline"]:
        return predict(fit_model(history, day), history, day), {"method": "model", **scores}
    return last_week_load(history, day), {"method": "last_week", "reason": "model did not beat baseline",
                                          **scores}
