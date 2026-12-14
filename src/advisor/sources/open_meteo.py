"""Open-Meteo forecast client: 15-min tilted irradiance and air temperature.

The free endpoint is for non-commercial use only. Set OPEN_METEO_API_KEY to use the
commercial endpoint (customer-api.open-meteo.com) once pilots are paying.
"""

from __future__ import annotations

import os
from datetime import date, timedelta

import httpx
import pandas as pd

FREE_URL = "https://api.open-meteo.com/v1/forecast"
PAID_URL = "https://customer-api.open-meteo.com/v1/forecast"


def fetch_tilted_irradiance(
    latitude: float,
    longitude: float,
    tilt_deg: float,
    azimuth_compass_deg: float,
    day: date,
    timeout: float = 20.0,
) -> pd.DataFrame:
    """15-min global tilted irradiance (W/m2) and temperature (C) for a local day.

    Index = slot start in Europe/Paris. Open-Meteo stamps 15-min radiation at the END of
    its interval, so values are shifted back by 15 minutes to label slot starts.
    """
    api_key = os.environ.get("OPEN_METEO_API_KEY")
    params = {
        "latitude": latitude,
        "longitude": longitude,
        "minutely_15": "global_tilted_irradiance,temperature_2m",
        "tilt": tilt_deg,
        # Open-Meteo azimuth: 0 = south, -90 = east, 90 = west.
        "azimuth": azimuth_compass_deg - 180,
        "timezone": "GMT",
        "start_date": (day - timedelta(days=1)).isoformat(),
        "end_date": (day + timedelta(days=1)).isoformat(),
    }
    url = FREE_URL
    if api_key:
        url, params["apikey"] = PAID_URL, api_key
    resp = httpx.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return parse_response(resp.json(), day)


def parse_response(payload: dict, day: date) -> pd.DataFrame:
    m15 = payload["minutely_15"]
    idx = pd.to_datetime(m15["time"]).tz_localize("UTC") - pd.Timedelta(minutes=15)
    df = pd.DataFrame(
        {"gti_wm2": m15["global_tilted_irradiance"], "temp_c": m15["temperature_2m"]}, index=idx
    ).tz_convert("Europe/Paris")
    df = df[df.index.date == day]
    return df.astype(float).fillna(0.0)
