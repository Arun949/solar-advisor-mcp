"""Tiny SQLite store for sites. Path from SOLAR_ADVISOR_DB, default ~/.solar-advisor/advisor.sqlite3."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from advisor.models import DailyPlan, Site


def db_path() -> Path:
    p = Path(os.environ.get("SOLAR_ADVISOR_DB", Path.home() / ".solar-advisor" / "advisor.sqlite3"))
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path())
    conn.execute("CREATE TABLE IF NOT EXISTS sites (site_id TEXT PRIMARY KEY, data TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS plans (site_id TEXT, day TEXT, data TEXT NOT NULL, "
                 "PRIMARY KEY (site_id, day))")
    conn.execute("CREATE TABLE IF NOT EXISTS pv_forecasts (site_id TEXT, day TEXT, issued_at TEXT, source TEXT, "
                 "kwh REAL, slots TEXT NOT NULL, PRIMARY KEY (site_id, day, issued_at))")
    conn.execute("CREATE TABLE IF NOT EXISTS credentials (site_id TEXT, vendor TEXT, external_id TEXT, "
                 "secret TEXT, PRIMARY KEY (site_id, vendor))")
    conn.execute("CREATE TABLE IF NOT EXISTS measurements (site_id TEXT, ts_utc TEXT, pv_kw REAL, load_kw REAL, "
                 "PRIMARY KEY (site_id, ts_utc))")
    conn.execute("CREATE TABLE IF NOT EXISTS spot_prices (ts_utc TEXT PRIMARY KEY, eur_mwh REAL NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS tempo_colors (day TEXT PRIMARY KEY, color TEXT NOT NULL)")
    return conn


def save_site(site: Site) -> None:
    with _conn() as conn:
        conn.execute("INSERT OR REPLACE INTO sites VALUES (?, ?)", (site.site_id, site.model_dump_json()))


def get_site(site_id: str) -> Site:
    with _conn() as conn:
        row = conn.execute("SELECT data FROM sites WHERE site_id = ?", (site_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown site '{site_id}'. Register it first with register_site.")
    return Site.model_validate_json(row[0])


def list_sites() -> list[Site]:
    with _conn() as conn:
        rows = conn.execute("SELECT data FROM sites ORDER BY site_id").fetchall()
    return [Site.model_validate_json(r[0]) for r in rows]


def save_plan(plan: DailyPlan) -> None:
    with _conn() as conn:
        conn.execute("INSERT OR REPLACE INTO plans VALUES (?, ?, ?)",
                     (plan.site_id, plan.day.isoformat(), plan.model_dump_json(exclude={"slots"})))


def get_plan(site_id: str, day: str) -> DailyPlan:
    with _conn() as conn:
        row = conn.execute("SELECT data FROM plans WHERE site_id = ? AND day = ?", (site_id, day)).fetchone()
    if row is None:
        raise ValueError(f"No stored plan for site '{site_id}' on {day}")
    return DailyPlan.model_validate_json(row[0])


def list_plans(site_id: str, start: str, end: str) -> list[DailyPlan]:
    with _conn() as conn:
        rows = conn.execute("SELECT data FROM plans WHERE site_id = ? AND day BETWEEN ? AND ? ORDER BY day",
                            (site_id, start, end)).fetchall()
    return [DailyPlan.model_validate_json(r[0]) for r in rows]


def save_tempo_colors(colors: dict[date, str]) -> None:
    with _conn() as conn:
        conn.executemany("INSERT OR REPLACE INTO tempo_colors VALUES (?, ?)",
                         [(d.isoformat(), c) for d, c in colors.items()])


def get_tempo_colors(days: list[date]) -> dict[date, str]:
    if not days:
        return {}
    with _conn() as conn:
        rows = conn.execute("SELECT day, color FROM tempo_colors WHERE day BETWEEN ? AND ?",
                            (min(days).isoformat(), max(days).isoformat())).fetchall()
    wanted = set(days)
    return {d: c for d, c in ((date.fromisoformat(r[0]), r[1]) for r in rows) if d in wanted}


def save_spot_prices(prices: pd.Series) -> None:
    """EUR/MWh per 15-min slot; index = tz-aware slot starts."""
    utc = prices.tz_convert("UTC")
    with _conn() as conn:
        conn.executemany("INSERT OR REPLACE INTO spot_prices VALUES (?, ?)",
                         [(t.strftime("%Y-%m-%dT%H:%M"), float(v)) for t, v in utc.items()])


def get_spot_prices(first: pd.Timestamp, last: pd.Timestamp) -> pd.Series:
    """Cached EUR/MWh for slot starts in [first, last], indexed in Europe/Paris."""
    a = first.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M")
    b = last.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M")
    with _conn() as conn:
        rows = conn.execute("SELECT ts_utc, eur_mwh FROM spot_prices WHERE ts_utc BETWEEN ? AND ? ORDER BY ts_utc",
                            (a, b)).fetchall()
    if not rows:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="Europe/Paris"))
    idx = pd.to_datetime([r[0] for r in rows]).tz_localize("UTC").tz_convert("Europe/Paris")
    return pd.Series([r[1] for r in rows], index=idx, dtype=float)


def save_pv_forecast(site_id: str, day: date, source: str, kw: pd.Series, issued_at: datetime) -> None:
    """Keep a weather-based PV forecast (kW per slot) to score it against measured PV later."""
    with _conn() as conn:
        conn.execute("INSERT OR REPLACE INTO pv_forecasts VALUES (?, ?, ?, ?, ?, ?)",
                     (site_id, day.isoformat(), issued_at.isoformat(timespec="seconds"), source,
                      round(float(kw.sum() * 0.25), 3), json.dumps([round(float(v), 4) for v in kw])))


def list_pv_forecasts(site_id: str, start: date, end: date) -> list[dict]:
    """Stored PV forecasts for days in [start, end], oldest issue first."""
    with _conn() as conn:
        rows = conn.execute("SELECT day, issued_at, source, kwh, slots FROM pv_forecasts "
                            "WHERE site_id = ? AND day BETWEEN ? AND ? ORDER BY day, issued_at",
                            (site_id, start.isoformat(), end.isoformat())).fetchall()
    return [{"day": date.fromisoformat(r[0]), "issued_at": datetime.fromisoformat(r[1]), "source": r[2],
             "kwh": r[3], "slot_kw": json.loads(r[4])} for r in rows]


def save_credentials(site_id: str, vendor: str, external_id: str, secret: str) -> None:
    """Monitoring-API credentials for a site. Never returned by any tool or resource."""
    with _conn() as conn:
        conn.execute("INSERT OR REPLACE INTO credentials VALUES (?, ?, ?, ?)", (site_id, vendor, external_id, secret))


def get_credentials(site_id: str, vendor: str) -> tuple[str, str]:
    with _conn() as conn:
        row = conn.execute("SELECT external_id, secret FROM credentials WHERE site_id = ? AND vendor = ?",
                           (site_id, vendor)).fetchone()
    if row is None:
        raise ValueError(f"Site '{site_id}' is not connected to {vendor} yet")
    return row[0], row[1]


def save_measurements(site_id: str, df: pd.DataFrame) -> int:
    """Measured 15-min pv_kw / load_kw (tz-aware index). Re-syncing a slot replaces it."""
    utc = df.tz_convert("UTC")
    pv = utc["pv_kw"] if "pv_kw" in utc else pd.Series(index=utc.index, dtype=float)
    ld = utc["load_kw"] if "load_kw" in utc else pd.Series(index=utc.index, dtype=float)

    def num(v: float) -> float | None:
        return None if pd.isna(v) else float(v)

    rows = [(site_id, t.strftime("%Y-%m-%dT%H:%M"), num(pv[t]), num(ld[t])) for t in utc.index]
    with _conn() as conn:
        conn.executemany("INSERT OR REPLACE INTO measurements VALUES (?, ?, ?, ?)", rows)
    return len(rows)


def get_measurements(site_id: str) -> pd.DataFrame:
    """All measured data for a site: columns load_kw, pv_kw, Europe/Paris 15-min index."""
    with _conn() as conn:
        rows = conn.execute("SELECT ts_utc, load_kw, pv_kw FROM measurements WHERE site_id = ? ORDER BY ts_utc",
                            (site_id,)).fetchall()
    if not rows:
        return pd.DataFrame(columns=["load_kw", "pv_kw"], index=pd.DatetimeIndex([], tz="Europe/Paris"))
    idx = pd.to_datetime([r[0] for r in rows]).tz_localize("UTC").tz_convert("Europe/Paris")
    return pd.DataFrame({"load_kw": [r[1] for r in rows], "pv_kw": [r[2] for r in rows]}, index=idx, dtype=float)
