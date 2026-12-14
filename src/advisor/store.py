"""Tiny SQLite store for sites. Path from SOLAR_ADVISOR_DB, default ~/.solar-advisor/advisor.sqlite3."""

from __future__ import annotations

import os
import sqlite3
from datetime import date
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
