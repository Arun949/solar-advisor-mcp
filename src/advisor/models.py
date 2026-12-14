"""Shared data models and the 15-minute time grid."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

import pandas as pd
from pydantic import BaseModel, Field

TZ = ZoneInfo("Europe/Paris")
SLOT_MINUTES = 15
SLOT_HOURS = SLOT_MINUTES / 60

LoadProfile = Literal["workshop", "shop", "office", "cold_storage", "farm"]


def day_slots(day: date) -> pd.DatetimeIndex:
    """Start times of every 15-min slot of a local (Europe/Paris) day.

    96 slots on a normal day, 92 or 100 on daylight-saving change days.
    """
    start = datetime.combine(day, time(0), tzinfo=TZ)
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=TZ)
    # Build in UTC so DST days get the right number of slots, then convert back.
    idx = pd.date_range(start.astimezone(ZoneInfo("UTC")), end.astimezone(ZoneInfo("UTC")),
                        freq=f"{SLOT_MINUTES}min", inclusive="left")
    return idx.tz_convert(TZ)


class Battery(BaseModel):
    capacity_kwh: float = Field(gt=0, description="Usable capacity in kWh")
    max_charge_kw: float = Field(gt=0)
    max_discharge_kw: float = Field(gt=0)
    round_trip_efficiency: float = Field(0.90, gt=0, le=1)
    min_soc_pct: float = Field(10, ge=0, le=100, description="Lowest state of charge allowed, % of capacity")
    max_soc_pct: float = Field(100, ge=0, le=100)
    allow_grid_charging: bool = Field(True, description="Whether the inverter may charge the battery from the grid")


class PVSystem(BaseModel):
    peak_kw: float = Field(gt=0, description="Installed PV power in kWp")
    tilt_deg: float = Field(30, ge=0, le=90)
    azimuth_deg: float = Field(180, ge=0, lt=360, description="Compass azimuth: 180 = south, 90 = east, 270 = west")
    performance_ratio: float = Field(0.85, gt=0, le=1, description="System losses (inverter, wiring, soiling)")


class Site(BaseModel):
    site_id: str
    name: str
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    pv: PVSystem
    battery: Battery
    subscribed_kva: float = Field(gt=0, description="Subscribed grid power (puissance souscrite), kVA ~ kW")
    tariff_id: str = Field("edf_hphc_night", description="Id from the tariff catalog")
    export_price_eur_kwh: float = Field(0.0, ge=0, description="Price paid for surplus sent to the grid")
    load_profile: LoadProfile = "workshop"
    daily_load_kwh: float = Field(gt=0, description="Typical weekday consumption in kWh")
    contact_email: str | None = Field(None, description="Where the nightly plan email goes")
    language: Literal["fr", "en"] = Field("fr", description="Language of emails and plans for this site")


class SlotPlan(BaseModel):
    start: datetime
    pv_kw: float
    load_kw: float
    price_import: float
    price_export: float
    charge_kw: float
    discharge_kw: float
    grid_import_kw: float
    grid_export_kw: float
    soc_kwh: float


class Block(BaseModel):
    action: Literal["charge_from_solar", "charge_from_grid", "discharge", "hold"]
    start: str
    end: str
    energy_kwh: float


class DailyPlan(BaseModel):
    site_id: str
    day: date
    tariff_id: str
    pv_source: str = Field("", description="Weather source actually used for the PV forecast")
    tempo_color: str | None = Field(None, description="Tempo colour used for the day (Tempo tariffs only)")
    tariff_note: str = Field("", description="Where the Tempo colour came from, or what was assumed")
    load_forecast_method: str = Field("profile", description="model, last_week or profile")
    cost_with_plan_eur: float
    cost_default_rule_eur: float
    cost_no_battery_eur: float
    savings_vs_default_eur: float
    pv_kwh: float
    load_kwh: float
    blocks: list[Block]
    summary: str
    slots: list[SlotPlan] | None = None


class PVForecast(BaseModel):
    site_id: str
    day: date
    source: str = Field(description="Weather source actually used")
    total_kwh: float
    peak_kw: float
    hourly_avg_kw: dict[str, float]
    slot_kw: list[float] = Field(description="kW per 15-min slot from 00:00 local time")


class PriceWindow(BaseModel):
    period: str
    start: str
    end: str
    price_eur_kwh: float


class TariffDay(BaseModel):
    tariff_id: str
    name: str
    day: date
    as_of: str
    source: str
    tempo_color: str | None = Field(None, description="Tempo colour used for the day (Tempo tariffs only)")
    note: str = ""
    windows: list[PriceWindow]


class ScheduleResult(BaseModel):
    cost_with_plan_eur: float
    cost_default_rule_eur: float
    savings_vs_default_eur: float
    charge_kw: list[float]
    discharge_kw: list[float]
    soc_kwh: list[float] = Field(description="State of charge at the end of each slot")


class LoadForecast(BaseModel):
    site_id: str
    day: date
    method: str = Field(description="model, last_week or profile")
    wape_model: float | None = Field(None, description="Backtest error of the model (lower is better)")
    wape_baseline: float | None = Field(None, description="Backtest error of same-weekday-last-week")
    note: str = ""
    total_kwh: float
    peak_kw: float
    slot_kw: list[float]


class TempoColors(BaseModel):
    start: date
    end: date
    source: str
    colors: dict[str, str] = Field(description="YYYY-MM-DD -> blue, white, red or unknown")
    counts: dict[str, int]
    note: str = ""


class SpotPrices(BaseModel):
    day: date
    source: str
    mean_eur_mwh: float
    min_eur_mwh: float
    max_eur_mwh: float
    cheapest_hours: list[str]
    dearest_hours: list[str]
    negative_slots: int = Field(description="15-min slots with a negative price")
    hourly_avg_eur_mwh: dict[str, float]
    slot_eur_mwh: list[float] = Field(description="EUR/MWh per 15-min slot from 00:00 local time")


class ConnectResult(BaseModel):
    site_id: str
    solaredge_site: dict
    connected: bool
    note: str = ""


class SyncResult(BaseModel):
    site_id: str
    start: date
    end: date
    synced_slots: int
    pv_kwh: float = 0.0
    load_kwh: float | None = None
    note: str = ""


class UploadResult(BaseModel):
    path: str = Field(description="Pass this as meter_csv_path or load_csv_path")
    rows: int


class EmailPreview(BaseModel):
    to: str | None
    subject: str
    text: str
