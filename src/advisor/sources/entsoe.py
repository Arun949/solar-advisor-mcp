"""French day-ahead (spot) prices from the ENTSO-E Transparency Platform.

Needs a free API token: register on https://transparency.entsoe.eu, then email
transparency@entsoe.eu with the subject "Restful API access" and the account's email. Put the
token in ENTSOE_API_TOKEN.

The French day-ahead auction runs at 12:00 CET and has used 15-minute products since
2025-10-01; results appear on ENTSO-E from about 13:00. Prices are EUR/MWh. They are cached in
the SQLite store, so a day is downloaded once.
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, time, timedelta
from xml.etree.ElementTree import Element  # nosec B405

import httpx
import pandas as pd
from defusedxml.ElementTree import fromstring

from advisor import store
from advisor.models import TZ, day_slots

DEFAULT_URL = "https://web-api.tp.entsoe.eu/api"
FRANCE = "10YFR-RTE------C"
SOURCE = "ENTSO-E Transparency Platform, day-ahead prices (France)"


class SpotUnavailable(RuntimeError):
    """No price for the asked day: no token, not published yet, or the service failed."""


def _url() -> str:
    return os.environ.get("ENTSOE_ENDPOINT_URL", DEFAULT_URL)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(node: Element, name: str) -> list[Element]:
    return [c for c in node if _local(c.tag) == name]


def _child(node: Element, name: str) -> Element | None:
    found = _children(node, name)
    return found[0] if found else None


def _text(node: Element | None, name: str) -> str | None:
    c = _child(node, name) if node is not None else None
    return c.text if c is not None else None


_RES = {"PT15M": 15, "PT30M": 30, "PT60M": 60, "PT1H": 60}


def parse_prices(xml_text: str) -> pd.Series:
    """EUR/MWh per 15-min slot (UTC index) from a Publication_MarketDocument.

    Handles curve type A03 (a missing position repeats the previous price) and hourly series
    (each hour spread over its four quarters). When the document holds both 15- and 60-minute
    series, the finer one wins.
    """
    root = fromstring(xml_text)
    if _local(root.tag) == "Acknowledgement_MarketDocument":
        reason = " ".join(t for r in root.iter() if _local(r.tag) == "text" and (t := (r.text or "").strip()))
        raise SpotUnavailable(f"ENTSO-E: {reason or 'no data'}")
    best: dict[pd.Timestamp, tuple[int, float]] = {}
    for ts in (n for n in root.iter() if _local(n.tag) == "TimeSeries"):
        curve = _text(ts, "curveType") or "A01"
        for period in _children(ts, "Period"):
            interval = _child(period, "timeInterval")
            start = pd.Timestamp(_text(interval, "start"))
            end = pd.Timestamp(_text(interval, "end"))
            minutes = _RES.get(_text(period, "resolution") or "", 0)
            if not minutes:
                continue
            step = pd.Timedelta(minutes=minutes)
            points = {
                int(_text(p, "position")): float(_text(p, "price.amount"))
                for p in _children(period, "Point")
            }
            n = int((end - start) / step)
            last = None
            for pos in range(1, n + 1):
                price = points.get(pos, last if curve == "A03" else None)
                if price is None:
                    continue
                last = price
                t0 = start + (pos - 1) * step
                for q in range(minutes // 15):
                    t = t0 + pd.Timedelta(minutes=15 * q)
                    if t not in best or minutes < best[t][0]:
                        best[t] = (minutes, price)
    if not best:
        raise SpotUnavailable("ENTSO-E answered without prices")
    s = pd.Series({t: v for t, (_, v) in best.items()}).sort_index()
    s.index = pd.DatetimeIndex(s.index).tz_convert("UTC")
    return s


def fetch_range(start: date, end: date, client: httpx.Client | None = None, timeout: float = 30.0) -> pd.Series:
    """Download local days [start, end] (one request) and cache them. Raises SpotUnavailable."""
    token = os.environ.get("ENTSOE_API_TOKEN", "").strip()
    if not token:
        raise SpotUnavailable("No ENTSO-E token: set ENTSOE_API_TOKEN (free, see README)")
    t0 = datetime.combine(start, time(0), tzinfo=TZ).astimezone(UTC)
    t1 = datetime.combine(end + timedelta(days=1), time(0), tzinfo=TZ).astimezone(UTC)
    params = {
        "documentType": "A44",
        "in_Domain": FRANCE,
        "out_Domain": FRANCE,
        "contract_MarketAgreement.type": "A01",
        "periodStart": t0.strftime("%Y%m%d%H%M"),
        "periodEnd": t1.strftime("%Y%m%d%H%M"),
        "securityToken": token,
    }
    own = client is None
    client = client or httpx.Client(timeout=timeout, headers={"User-Agent": "solar-advisor-mcp"})
    try:
        resp = client.get(_url(), params=params)
    except httpx.HTTPError as exc:
        raise SpotUnavailable(f"ENTSO-E request failed: {type(exc).__name__}") from None
    finally:
        if own:
            client.close()
    if resp.status_code == 401:
        raise SpotUnavailable("ENTSO-E refused the token (401): check ENTSOE_API_TOKEN")
    if resp.status_code >= 400 and "Acknowledgement_MarketDocument" not in resp.text:
        raise SpotUnavailable(f"ENTSO-E answered HTTP {resp.status_code}")
    prices = parse_prices(resp.text)
    store.save_spot_prices(prices)
    return prices


def day_prices(day: date, client: httpx.Client | None = None) -> pd.Series:
    """EUR/MWh for every 15-min slot of a local day (index = slot start, Europe/Paris).

    Cache first, then ENTSO-E. Raises SpotUnavailable if any slot is missing.
    """
    idx = day_slots(day)
    cached = store.get_spot_prices(idx[0], idx[-1])
    if len(cached.reindex(idx).dropna()) < len(idx):
        fetch_range(day, day, client)
        cached = store.get_spot_prices(idx[0], idx[-1])
    out = cached.reindex(idx)
    if out.isna().any():
        raise SpotUnavailable(f"ENTSO-E has no complete price curve for {day.isoformat()} yet "
                              "(published around 13:00 the day before)")
    return out

