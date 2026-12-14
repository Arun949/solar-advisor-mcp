"""EDF Tempo day colours (blue / white / red), from RTE via the free Jour Tempo API.

No key needed. Source: https://jourtempo.fr/api/ (data: RTE "Tempo Like Supply Contract").
Credit "RTE, via Jour Tempo" when colours are shown publicly. The site asks clients to call at
most every 30 minutes, so colours are cached in the SQLite store and the live file is only
fetched when a needed day is missing:

- tempo.json: yesterday, today and tomorrow (tomorrow is "unknown" until RTE publishes,
  usually around 10:30-11:00 Paris time).
- tempo-historique.csv: every day since 2014-09-01 (columns date,couleur,saison).

Set SOLAR_ADVISOR_TEMPO=off to never call the network (cache only), or
SOLAR_ADVISOR_TEMPO_BASE to point at a mirror.
"""

from __future__ import annotations

import csv
import io
import os
import time
from datetime import date, datetime, timedelta
from typing import Any, Literal

import httpx

from advisor import store
from advisor.models import TZ

MIN_REFETCH_S = 600  # Jour Tempo asks for 30 min between calls, 10 min at the least
_last_fetch: dict[str, float] = {}
DEFAULT_BASE = "https://jourtempo.fr/api/v1"
SOURCE = "RTE, via Jour Tempo (jourtempo.fr)"
Color = Literal["blue", "white", "red"]

_NAMES: dict[str, Color] = {
    "blue": "blue", "bleu": "blue", "tempo_bleu": "blue", "1": "blue",
    "white": "white", "blanc": "white", "tempo_blanc": "white", "2": "white",
    "red": "red", "rouge": "red", "tempo_rouge": "red", "3": "red",
}


def normalize(value: Any) -> Color | None:
    """'bleu', 'BLUE', 'TEMPO_ROUGE', 1/2/3 ... -> blue/white/red. Unknown or not yet published -> None."""
    if value is None or isinstance(value, bool):
        return None
    return _NAMES.get(str(value).strip().lower())


def _base() -> str:
    return os.environ.get("SOLAR_ADVISOR_TEMPO_BASE", DEFAULT_BASE).rstrip("/")


def _online() -> bool:
    return os.environ.get("SOLAR_ADVISOR_TEMPO", "").lower() not in ("off", "0", "false", "no")


def parse_json(payload: Any) -> dict[date, Color]:
    """Pull every {date, colour} pair out of tempo.json, whatever the nesting.

    Accepts objects that hold a date under 'date'/'jour'/'dateJour' and a colour under
    'code'/'couleur'/'color'/'codeJour'/'value'. Days whose colour is not known yet are skipped.
    """
    out: dict[date, Color] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            raw_day = next((node[k] for k in ("date", "jour", "dateJour", "applicationDate") if k in node), None)
            raw_col = next((node[k] for k in ("code", "couleur", "color", "codeJour", "value") if k in node), None)
            if isinstance(raw_day, str) and raw_col is not None:
                try:
                    d = date.fromisoformat(raw_day[:10])
                except ValueError:
                    d = None
                c = normalize(raw_col)
                if d and c:
                    out[d] = c
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(payload)
    return out


def parse_csv(text: str) -> dict[date, Color]:
    """tempo-historique.csv: date,couleur,saison."""
    out: dict[date, Color] = {}
    for row in csv.DictReader(io.StringIO(text)):
        c = normalize(row.get("couleur") or row.get("color"))
        try:
            d = date.fromisoformat((row.get("date") or "")[:10])
        except ValueError:
            continue
        if c:
            out[d] = c
    return out


def fetch_recent(client: httpx.Client) -> dict[date, Color]:
    resp = client.get(f"{_base()}/tempo.json")
    resp.raise_for_status()
    return parse_json(resp.json())


def fetch_history(client: httpx.Client) -> dict[date, Color]:
    resp = client.get(f"{_base()}/tempo-historique.csv")
    resp.raise_for_status()
    return parse_csv(resp.text)


def colors_for(
    days: list[date], client: httpx.Client | None = None, timeout: float = 15.0
) -> tuple[dict[date, Color], list[str]]:
    """Colours for the given days: cache first, then the network for what is missing.

    Returns (colours found, notes). Days still unknown (not published yet, offline, or the
    service is down) are left out; callers decide the fallback and should report it.
    """
    wanted = sorted(set(days))
    found = store.get_tempo_colors(wanted)
    notes: list[str] = []
    missing = [d for d in wanted if d not in found]
    if not missing:
        return found, notes
    if not _online():
        return found, ["Tempo lookup is off (SOLAR_ADVISOR_TEMPO=off); using cached colours only."]

    own = client is None
    if own and time.monotonic() - _last_fetch.get(_base(), -1e9) < MIN_REFETCH_S:
        return found, ["Tempo colours were fetched less than 10 minutes ago; not asking again yet."]
    if own:
        _last_fetch[_base()] = time.monotonic()
    client = client or httpx.Client(timeout=timeout, headers={"User-Agent": "solar-advisor-mcp"})
    try:
        today = datetime.now(TZ).date()
        fetched: dict[date, Color] = {}
        try:
            if any(d >= today - timedelta(days=1) for d in missing):
                fetched.update(fetch_recent(client))
            if any(d < today - timedelta(days=1) and d not in fetched for d in missing):
                fetched.update(fetch_history(client))
        except (httpx.HTTPError, ValueError) as exc:
            notes.append(f"Tempo colours unavailable from {SOURCE}: {type(exc).__name__}.")
        if fetched:
            store.save_tempo_colors(fetched)
            found.update({d: c for d, c in fetched.items() if d in set(wanted)})
    finally:
        if own:
            client.close()
    return found, notes
