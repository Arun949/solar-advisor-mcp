"""French electricity tariffs: load the catalog and price every 15-min slot of a day."""

from __future__ import annotations

from datetime import date, time, timedelta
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


def is_tempo(tariff_id: str) -> bool:
    return get(tariff_id)["kind"] == "tempo"


def resolve_tempo(
    tariff_id: str,
    day: date,
    color: TempoColor | None = None,
    color_previous_day: TempoColor | None = None,
) -> tuple[TempoColor, TempoColor, str]:
    """The Tempo colours to price `day` with: (day colour, previous day colour, note).

    Colours passed in win. Missing ones are looked up (RTE via Jour Tempo, cached). If a colour
    is still unknown (not published yet or offline), blue is assumed and the note says so.
    For non-Tempo tariffs this returns ("blue", "blue", "").
    """
    if not is_tempo(tariff_id):
        return "blue", "blue", ""
    from advisor.sources import tempo  # local import: the store is only needed for Tempo

    prev_day = day - timedelta(days=1)
    need = [d for d, c in ((day, color), (prev_day, color_previous_day)) if c is None]
    found, notes = tempo.colors_for(need) if need else ({}, [])
    day_c = color or found.get(day)
    prev_c = color_previous_day or found.get(prev_day)
    parts = []
    if color is None and day_c:
        parts.append(f"{day.isoformat()} is {day_c} ({tempo.SOURCE})")
    if day_c is None:
        parts.append(f"colour for {day.isoformat()} not published yet, assumed blue "
                     "(RTE publishes it around 11:00 the day before)")
        day_c = "blue"
    if prev_c is None:
        prev_c = day_c if color_previous_day is None and color is not None else "blue"
        if color is None:
            parts.append(f"colour for {prev_day.isoformat()} unknown, assumed {prev_c} before 06:00")
    return day_c, prev_c, "; ".join(parts + notes)


def is_spot(tariff_id: str) -> bool:
    return get(tariff_id)["kind"] == "spot"


def resolve_spot(day: date) -> tuple[pd.Series, str]:
    """Day-ahead EUR/MWh for `day` and a note. If the day is not available (no token, not
    published yet), the most recent cached day of the past week stands in and the note says so.
    Raises ValueError when there is nothing to fall back on."""
    from advisor import store
    from advisor.sources import entsoe

    try:
        return entsoe.day_prices(day), f"day-ahead prices for {day.isoformat()} ({entsoe.SOURCE})"
    except entsoe.SpotUnavailable as exc:
        reason = str(exc)
    for back in range(1, 8):
        proxy = day - timedelta(days=back)
        idx = day_slots(proxy)
        cached = store.get_spot_prices(idx[0], idx[-1]).reindex(idx)
        if not cached.isna().any():
            target = day_slots(day)
            # Same clock time on the proxy day (DST days: nearest slot).
            by_clock = {ts.strftime("%H:%M"): v for ts, v in cached.items()}
            values = [by_clock.get(ts.strftime("%H:%M"), float(cached.mean())) for ts in target]
            return pd.Series(values, index=target), (
                f"{reason}. Using the prices of {proxy.isoformat()} as an estimate.")
    raise ValueError(f"{reason}. No recent prices cached to estimate from.")


def price_day(
    tariff_id: str,
    day: date,
    tempo_color: TempoColor | None = None,
    tempo_color_previous_day: TempoColor | None = None,
) -> tuple[pd.DataFrame, TempoColor | None, str]:
    """Prices for a site's tariff on a day, fetching what the tariff needs (Tempo colour or
    day-ahead prices). Returns (slot prices, Tempo colour used or None, note)."""
    if is_spot(tariff_id):
        spot, note = resolve_spot(day)
        return slot_prices(tariff_id, day, spot_eur_mwh=spot), None, note
    color, prev, note = resolve_tempo(tariff_id, day, tempo_color, tempo_color_previous_day)
    return slot_prices(tariff_id, day, color, prev), (color if is_tempo(tariff_id) else None), note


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
    spot_eur_mwh: pd.Series | None = None,
) -> pd.DataFrame:
    """Import price per 15-min slot for a local day.

    Spot-indexed tariffs need `spot_eur_mwh` (EUR/MWh per slot of the day, see `price_day`).

    Returns a frame indexed by slot start with columns `price` (EUR/kWh) and `period`
    (e.g. "HP", "HC", "HP red"). For Tempo, slots before 06:00 belong to the previous
    Tempo day, so they use `tempo_color_previous_day` (defaults to `tempo_color`).
    """
    t = get(tariff_id)
    idx = day_slots(day)
    prices, periods = [], []
    kind = t["kind"]
    if kind == "spot":
        if spot_eur_mwh is None:
            raise ValueError(f"Tariff '{tariff_id}' follows the day-ahead price: spot prices are needed")
        spot = spot_eur_mwh.reindex(idx).to_numpy()
        price = spot / 1000 * t.get("spot_factor", 1.0) + t.get("adder_eur_kwh", 0.0)
        return pd.DataFrame({"price": price, "period": ["spot"] * len(idx)}, index=idx)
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
        if out and out[-1]["period"] == row["period"] and out[-1]["price_eur_kwh"] == round(float(row["price"]), 4):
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
