"""French electricity tariffs: load the catalog and price every 15-min slot of a day."""

from __future__ import annotations

from datetime import date, time
from functools import lru_cache
from pathlib import Path
from typing import Literal

import pandas as pd
import yaml

from advisor.models import day_slots

CATALOG_DIR = Path(__file__).parent / "catalog"
TempoColor = Literal["blue", "white", "red"]


@lru_cache
def catalog() -> dict[str, dict]:
    """All tariffs in the catalog folder, keyed by id."""
    out = {}
    for path in sorted(CATALOG_DIR.glob("*.yaml")):
        data = yaml.safe_load(path.read_text())
        out[data["id"]] = data
    return out


def get(tariff_id: str) -> dict:
    try:
        return catalog()[tariff_id]
    except KeyError:
        raise ValueError(f"Unknown tariff '{tariff_id}'. Known: {', '.join(catalog())}") from None


def _hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def in_windows(t: time, windows: list[list[str]]) -> bool:
    """True if local time t falls inside any [start, end) window. Windows may wrap midnight."""
    for start_s, end_s in windows:
        start, end = _hhmm(start_s), _hhmm(end_s)
        if start <= end:
            if start <= t < end:
                return True
        elif t >= start or t < end:  # wraps midnight, e.g. 22:00-06:00
            return True
    return False


def slot_prices(
    tariff_id: str,
    day: date,
    tempo_color: TempoColor = "blue",
    tempo_color_previous_day: TempoColor | None = None,
) -> pd.DataFrame:
    """Import price per 15-min slot for a local day.

    Returns a frame indexed by slot start with columns `price` (EUR/kWh) and `period`
    (e.g. "HP", "HC", "HP red"). For Tempo, slots before 06:00 belong to the previous
    Tempo day, so they use `tempo_color_previous_day` (defaults to `tempo_color`).
    """
    t = get(tariff_id)
    idx = day_slots(day)
    prices, periods = [], []
    kind = t["kind"]
    for ts in idx:
        lt = ts.time()
        if kind == "base":
            prices.append(t["price"])
            periods.append("Base")
        elif kind == "hphc":
            off = in_windows(lt, t["offpeak_windows"])
            prices.append(t["offpeak_price"] if off else t["peak_price"])
            periods.append("HC" if off else "HP")
        elif kind == "tempo":
            color = (tempo_color_previous_day or tempo_color) if lt < time(6) else tempo_color
            off = in_windows(lt, t["offpeak_windows"])
            band = "offpeak" if off else "peak"
            prices.append(t["prices"][color][band])
            periods.append(f"{'HC' if off else 'HP'} {color}")
        else:
            raise ValueError(f"Tariff kind '{kind}' is not supported yet")
    return pd.DataFrame({"price": prices, "period": periods}, index=idx)


def summarize_periods(prices: pd.DataFrame) -> list[dict]:
    """Collapse consecutive slots with the same period into readable windows."""
    out: list[dict] = []
    for ts, row in prices.iterrows():
        if out and out[-1]["period"] == row["period"]:
            out[-1]["end"] = (ts + pd.Timedelta(minutes=15)).strftime("%H:%M")
        else:
            out.append({
                "period": row["period"],
                "start": ts.strftime("%H:%M"),
                "end": (ts + pd.Timedelta(minutes=15)).strftime("%H:%M"),
                "price_eur_kwh": round(float(row["price"]), 4),
            })
    for w in out:
        if w["end"] == "00:00":
            w["end"] = "24:00"
    return out
