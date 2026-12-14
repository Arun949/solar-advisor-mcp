"""PV production forecast in kW per 15-min slot."""

from __future__ import annotations

from datetime import date
from typing import Literal

import httpx
import pandas as pd
import pvlib

from advisor.models import PVSystem, day_slots
from advisor.sources import open_meteo

TEMP_COEFF_PER_C = -0.004  # typical crystalline silicon power loss per degree above 25 C
NOCT_RISE_PER_WM2 = 0.03  # cell temperature rise above air, per W/m2 of irradiance


def irradiance_to_kw(gti_wm2: pd.Series, temp_c: pd.Series, pv: PVSystem) -> pd.Series:
    """Simple PVWatts-style model: kWp x irradiance/1000 x performance ratio x temperature derate."""
    cell_temp = temp_c + NOCT_RISE_PER_WM2 * gti_wm2
    derate = 1 + TEMP_COEFF_PER_C * (cell_temp - 25)
    kw = pv.peak_kw * gti_wm2 / 1000 * pv.performance_ratio * derate
    return kw.clip(lower=0, upper=pv.peak_kw)


def clearsky_tilted(latitude: float, longitude: float, pv: PVSystem, day: date) -> pd.DataFrame:
    """Clear-sky irradiance on the panel plane from pvlib: an offline upper bound."""
    idx = day_slots(day)
    mid = idx + pd.Timedelta(minutes=7, seconds=30)
    loc = pvlib.location.Location(latitude, longitude, tz="Europe/Paris")
    cs = loc.get_clearsky(mid)
    sun = loc.get_solarposition(mid)
    poa = pvlib.irradiance.get_total_irradiance(
        surface_tilt=pv.tilt_deg,
        surface_azimuth=pv.azimuth_deg,
        solar_zenith=sun["apparent_zenith"],
        solar_azimuth=sun["azimuth"],
        dni=cs["dni"], ghi=cs["ghi"], dhi=cs["dhi"],
    )
    gti = poa["poa_global"].fillna(0).clip(lower=0).to_numpy()
    return pd.DataFrame({"gti_wm2": gti, "temp_c": 15.0}, index=idx)


def forecast_pv(
    latitude: float,
    longitude: float,
    pv: PVSystem,
    day: date,
    source: Literal["open-meteo", "clearsky"] = "open-meteo",
    cloud_factor: float = 1.0,
) -> tuple[pd.Series, str]:
    """PV kW per slot and the source actually used.

    Falls back to a clear-sky estimate (scaled by `cloud_factor`) if Open-Meteo is unreachable.
    """
    used = source
    weather = None
    if source == "open-meteo":
        try:
            weather = open_meteo.fetch_tilted_irradiance(
                latitude, longitude, pv.tilt_deg, pv.azimuth_deg, day
            )
        except (httpx.HTTPError, KeyError, ValueError) as exc:  # network down, rate-limited, bad response
            used = f"clearsky (Open-Meteo unavailable: {type(exc).__name__})"
    if weather is None:
        weather = clearsky_tilted(latitude, longitude, pv, day)
        weather["gti_wm2"] *= cloud_factor
    weather = weather.reindex(day_slots(day), fill_value=0.0)
    return irradiance_to_kw(weather["gti_wm2"], weather["temp_c"], pv).rename("pv_kw"), used


def record(site_id: str, day: date, kw: pd.Series, source_used: str) -> bool:
    """Store a forecast for later scoring, but only a real weather forecast (not clear-sky)."""
    if source_used != "open-meteo":
        return False
    from datetime import datetime

    from advisor import store
    from advisor.models import TZ

    store.save_pv_forecast(site_id, day, source_used, kw, datetime.now(TZ))
    return True
