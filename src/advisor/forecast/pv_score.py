"""Score stored PV forecasts against measured PV.

For each day the forecast used is the last one issued before the day began (the forecast a
plan made the evening before would have used). The yardstick is persistence: "tomorrow's
production = today's", matched by clock time. Skill > 0 means the weather forecast beats it.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from advisor import store
from advisor.models import SLOT_HOURS, TZ, Site, day_slots


class PVDayScore(BaseModel):
    day: date
    issued_at: datetime
    lead_hours: float = Field(description="Hours between the forecast and the start of the day")
    forecast_kwh: float
    actual_kwh: float
    error_kwh: float = Field(description="forecast - actual (positive = forecast too high)")
    mae_kw: float
    persistence_mae_kw: float | None = None


class PVScoreReport(BaseModel):
    site_id: str
    start: date
    end: date
    days_scored: int
    days_without_forecast: list[date]
    forecast_kwh: float
    actual_kwh: float
    bias_pct: float | None = Field(None, description="Total forecast vs actual energy, in % of actual")
    nmae_pct: float | None = Field(None, description="Mean absolute error in % of the PV peak power")
    skill_vs_persistence: float | None = Field(
        None, description="1 - MAE(forecast) / MAE(yesterday's production); > 0 = forecast is better")
    verdict: str
    daily: list[PVDayScore]


def _by_clock(s: pd.Series, day: date) -> np.ndarray:
    m = {ts.strftime("%H:%M"): v for ts, v in s.items()}
    return np.array([m.get(ts.strftime("%H:%M"), np.nan) for ts in day_slots(day)], dtype=float)


def score(site: Site, history: pd.DataFrame, start: date, end: date, day_ahead_only: bool = True) -> PVScoreReport:
    """`history` has a `pv_kw` column (measured, 15-min, Europe/Paris index)."""
    stored = store.list_pv_forecasts(site.site_id, start, end)
    pv = history["pv_kw"]
    rows: list[PVDayScore] = []
    missing: list[date] = []
    d = start
    while d <= end:
        idx = day_slots(d)
        actual = pv.reindex(idx).to_numpy(dtype=float)
        if np.isnan(actual).any():
            d += timedelta(days=1)
            continue
        day_start = datetime.combine(d, time(0), tzinfo=TZ)
        cands = [f for f in stored if f["day"] == d and len(f["slot_kw"]) == len(idx)]
        pool = [f for f in cands if f["issued_at"] < day_start] if day_ahead_only else cands
        if not pool:
            missing.append(d)
            d += timedelta(days=1)
            continue
        f = pool[-1]  # latest issue
        fc = np.array(f["slot_kw"], dtype=float)
        prev = pv[pv.index.date == d - timedelta(days=1)]
        pers = _by_clock(prev, d) if len(prev) else None
        pers_mae = None
        if pers is not None and not np.isnan(pers).any():
            pers_mae = round(float(np.abs(pers - actual).mean()), 4)
        rows.append(PVDayScore(
            day=d, issued_at=f["issued_at"],
            lead_hours=round((day_start - f["issued_at"]).total_seconds() / 3600, 1),
            forecast_kwh=round(float(fc.sum() * SLOT_HOURS), 1),
            actual_kwh=round(float(actual.sum() * SLOT_HOURS), 1),
            error_kwh=round(float((fc - actual).sum() * SLOT_HOURS), 1),
            mae_kw=round(float(np.abs(fc - actual).mean()), 4),
            persistence_mae_kw=pers_mae,
        ))
        d += timedelta(days=1)

    fc_kwh = sum(r.forecast_kwh for r in rows)
    act_kwh = sum(r.actual_kwh for r in rows)
    bias = round((fc_kwh - act_kwh) / act_kwh * 100, 1) if act_kwh > 0 else None
    nmae = round(float(np.mean([r.mae_kw for r in rows])) / site.pv.peak_kw * 100, 1) if rows else None
    paired = [r for r in rows if r.persistence_mae_kw]
    skill = None
    if paired:
        skill = round(1 - sum(r.mae_kw for r in paired) / sum(r.persistence_mae_kw for r in paired), 2)

    if not rows:
        verdict = ("No stored forecast matches measured days yet. Forecasts are saved each time "
                   "get_pv_forecast or daily_plan runs with Open-Meteo; run daily_plan every evening.")
    else:
        parts = [f"{len(rows)} day(s) scored"]
        if bias is not None:
            parts.append(f"forecast energy {'+' if bias >= 0 else ''}{bias}% vs measured")
        if skill is not None:
            parts.append(f"{'beats' if skill > 0 else 'does not beat'} 'same as yesterday' "
                         f"(skill {skill:+.2f})")
        if bias is not None and abs(bias) > 15:
            parts.append("check the site's kWp, tilt, azimuth and losses: a steady bias usually means "
                         "the PV settings are off")
        verdict = "; ".join(parts) + "."
    return PVScoreReport(
        site_id=site.site_id, start=start, end=end, days_scored=len(rows), days_without_forecast=missing,
        forecast_kwh=round(fc_kwh, 1), actual_kwh=round(act_kwh, 1), bias_pct=bias, nmae_pct=nmae,
        skill_vs_persistence=skill, verdict=verdict, daily=rows,
    )
