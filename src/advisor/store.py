"""Tiny SQLite store for sites. Path from SOLAR_ADVISOR_DB, default ~/.solar-advisor/advisor.sqlite3."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from advisor.models import Site


def db_path() -> Path:
    p = Path(os.environ.get("SOLAR_ADVISOR_DB", Path.home() / ".solar-advisor" / "advisor.sqlite3"))
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path())
    conn.execute("CREATE TABLE IF NOT EXISTS sites (site_id TEXT PRIMARY KEY, data TEXT NOT NULL)")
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
