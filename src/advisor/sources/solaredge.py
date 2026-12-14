"""SolarEdge Monitoring API: measured PV production and site consumption, every 15 minutes.

The site owner (or installer) creates an API key in the SolarEdge monitoring portal
(Admin > Site Access > API Access). Read-only: nothing here controls the inverter.

Limits (SolarEdge): 300 requests a day per key and site, 3 at a time, at most one month per
powerDetails request. Times are in the site's local time zone. Consumption needs a consumption
meter on the site; without one only PV is returned.
"""

from __future__ import annotations

from datetime import date, timedelta

import httpx
import pandas as pd

from advisor.models import TZ

BASE_URL = "https://monitoringapi.solaredge.com"
MAX_DAYS = 28  # stay under the one-month limit per request


class SolarEdgeError(RuntimeError):
    """A failed SolarEdge call. Messages never include the API key."""


def _get(client: httpx.Client, path: str, api_key: str, params: dict | None = None) -> dict:
    try:
        resp = client.get(f"{BASE_URL}{path}", params={**(params or {}), "api_key": api_key})
    except httpx.HTTPError as exc:
        raise SolarEdgeError(f"SolarEdge request failed: {type(exc).__name__}") from None
    if resp.status_code == 403:
        raise SolarEdgeError("SolarEdge refused the request (403): wrong API key or site id, "
                             "or a period longer than one month")
    if resp.status_code == 429:
        raise SolarEdgeError("SolarEdge daily request limit reached (300 per day); try tomorrow")
    if resp.status_code >= 400:
        raise SolarEdgeError(f"SolarEdge answered HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError:
        raise SolarEdgeError("SolarEdge answered with something that is not JSON") from None


def site_details(se_site_id: str, api_key: str, client: httpx.Client | None = None) -> dict:
    """Name, peak power (kWp) and time zone of a SolarEdge site. Used to check a key works."""
    own = client is None
    client = client or httpx.Client(timeout=30.0)
    try:
        d = _get(client, f"/site/{se_site_id}/details", api_key).get("details", {})
    finally:
        if own:
            client.close()
    return {"name": d.get("name"), "peak_kw": d.get("peakPower"),
            "time_zone": (d.get("location") or {}).get("timeZone"), "status": d.get("status")}


def parse_power_details(payload: dict, tz: str = "Europe/Paris") -> pd.DataFrame:
    """powerDetails JSON -> frame with pv_kw (and load_kw if metered), tz-aware 15-min index."""
    pd_ = payload.get("powerDetails") or {}
    scale = {"W": 0.001, "kW": 1.0, "MW": 1000.0}.get(pd_.get("unit", "W"), 0.001)
    cols = {}
    for meter in pd_.get("meters") or []:
        name = {"PRODUCTION": "pv_kw", "CONSUMPTION": "load_kw"}.get(str(meter.get("type", "")).upper())
        if not name:
            continue
        vals = {v["date"]: v.get("value") for v in meter.get("values") or [] if "date" in v}
        cols[name] = pd.Series(vals, dtype=float) * scale
    if not cols:
        return pd.DataFrame(columns=["pv_kw", "load_kw"])
    df = pd.DataFrame(cols)
    idx = pd.to_datetime(df.index)
    try:
        idx = idx.tz_localize(tz, ambiguous="infer", nonexistent="shift_forward")
    except Exception:  # DST fall-back hour that can't be inferred: drop it  # noqa: BLE001
        idx = idx.tz_localize(tz, ambiguous="NaT", nonexistent="shift_forward")
    df.index = idx
    df = df[df.index.notna()].sort_index()
    df = df[~df.index.duplicated()]
    return df.clip(lower=0)


def fetch_power(
    se_site_id: str, api_key: str, start: date, end: date, client: httpx.Client | None = None
) -> pd.DataFrame:
    """Measured 15-min PV and consumption for local days [start, end], in chunks of 28 days."""
    own = client is None
    client = client or httpx.Client(timeout=60.0)
    frames = []
    try:
        d = start
        while d <= end:
            chunk_end = min(end, d + timedelta(days=MAX_DAYS - 1))
            payload = _get(client, f"/site/{se_site_id}/powerDetails", api_key, {
                "meters": "PRODUCTION,CONSUMPTION",
                "startTime": f"{d.isoformat()} 00:00:00",
                "endTime": f"{chunk_end.isoformat()} 23:59:59",
            })
            frames.append(parse_power_details(payload, str(TZ)))
            d = chunk_end + timedelta(days=1)
    finally:
        if own:
            client.close()
    frames = [f for f in frames if len(f)]
    if not frames:
        return pd.DataFrame(columns=["pv_kw", "load_kw"])
    return pd.concat(frames).sort_index()
