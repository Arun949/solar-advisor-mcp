"""MCP server: the advice-mode MVP exposed as tools, resources and prompts.

Run locally over stdio:   solar-advisor-mcp
Run over HTTP:            solar-advisor-mcp --http --port 8000
"""

from __future__ import annotations

import argparse
import functools
import hmac
import json
import os
import re
from datetime import date, datetime, timedelta
from importlib import metadata
from pathlib import Path
from typing import Literal

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.requests import Request
from starlette.responses import JSONResponse

from advisor import notify, planner, savings, store, tariffs, tracking
from advisor import optimize as opt
from advisor.forecast import load as load_fc
from advisor.forecast import pv as pv_fc
from advisor.forecast import pv_score
from advisor.models import (
    TZ,
    Battery,
    ConnectResult,
    DailyPlan,
    EmailPreview,
    LoadForecast,
    LoadProfile,
    PriceWindow,
    PVForecast,
    PVSystem,
    ScheduleResult,
    Site,
    SpotPrices,
    SyncResult,
    TariffDay,
    TempoColors,
    UploadResult,
)
from advisor.sources import entsoe as entsoe_src
from advisor.sources import solaredge as solaredge_src
from advisor.sources import tempo as tempo_src

try:
    VERSION = metadata.version("solar-advisor-mcp")
except metadata.PackageNotFoundError:  # running from a source tree without install
    VERSION = "0.0.0"

mcp = MCPServer(
    name="solar-advisor",
    title="Solar + battery advisor",
    version=VERSION,
    instructions=(
        "Advises French small businesses that own solar panels and a battery. Register a site once, "
        "then call daily_plan for tomorrow's charge/discharge plan and its savings versus the "
        "inverter's default setting. Prices are in EUR, power in kW, energy in kWh, times in "
        "Europe/Paris, 15-minute slots. Advice only: nothing here controls equipment."
    ),
)


def _parse_day(day: str | None) -> date:
    """'tomorrow' (default), 'today', or YYYY-MM-DD, in Europe/Paris."""
    today = datetime.now(TZ).date()
    if day in (None, "", "tomorrow"):
        return today + timedelta(days=1)
    if day == "today":
        return today
    return date.fromisoformat(day)


def tool():
    """`mcp.tool()`, but a ValueError reaches the model as a readable error.

    The SDK hides the message of any exception other than ToolError ("Error executing tool"),
    and our tools use ValueError for every expected problem (unknown site, missing data...).
    """
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except ValueError as exc:
                raise ToolError(str(exc)) from None
        return mcp.tool()(wrapper)
    return deco


@mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)
async def healthz(_: Request) -> JSONResponse:
    """Open health check for hosting (HTTP mode only)."""
    return JSONResponse({"status": "ok", "version": VERSION})


@mcp.custom_route("/admin/nightly", methods=["POST"], include_in_schema=False)
async def admin_nightly(request: Request) -> JSONResponse:
    """Run the nightly plan emails (hosted mode). Needs SOLAR_ADVISOR_ADMIN_TOKEN as bearer token."""
    admin = os.environ.get("SOLAR_ADVISOR_ADMIN_TOKEN", "").encode()
    scheme, _, given = request.headers.get("authorization", "").encode().partition(b" ")
    if not admin or scheme.lower() != b"bearer" or not hmac.compare_digest(given.strip(), admin):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    day = request.query_params.get("day")
    results = await anyio.to_thread.run_sync(lambda: notify.nightly(_parse_day(day) if day else None))
    return JSONResponse({"results": [r.model_dump(mode="json") for r in results]})


def _data_dir() -> Path:
    return Path(os.environ.get("SOLAR_ADVISOR_DATA_DIR", store.db_path().parent / "uploads"))


def _csv_path(path: str) -> str:
    """In hosted mode, only files under the data folder can be read (no reading the server's disk)."""
    if os.environ.get("SOLAR_ADVISOR_RESTRICT_PATHS") != "1":
        return path
    base = _data_dir().resolve()
    p = Path(path)
    resolved = (p if p.is_absolute() else base / p).resolve()
    if not resolved.is_relative_to(base):
        raise ValueError("On the hosted server, CSV files must be uploaded first with upload_csv "
                         "and referenced by the path it returns.")
    return str(resolved)


def _meter_history(site_id: str, meter_csv_path: str | None):
    """Measured data from a CSV, or else what sync_measurements stored for the site."""
    if meter_csv_path:
        return load_fc.read_meter_csv(_csv_path(meter_csv_path))
    df = store.get_measurements(site_id)
    if df.empty:
        raise ValueError("No measured data: pass meter_csv_path, or connect the inverter "
                         "(connect_solaredge) and run sync_measurements first")
    return df


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "site"


@tool()
def register_site(
    name: str,
    latitude: float,
    longitude: float,
    pv_peak_kw: float,
    battery_capacity_kwh: float,
    battery_max_charge_kw: float,
    battery_max_discharge_kw: float,
    subscribed_kva: float,
    daily_load_kwh: float,
    tariff_id: str = "edf_hphc_night",
    load_profile: LoadProfile = "workshop",
    pv_tilt_deg: float = 30,
    pv_azimuth_deg: float = 180,
    battery_round_trip_efficiency: float = 0.90,
    battery_min_soc_pct: float = 10,
    battery_allows_grid_charging: bool = True,
    export_price_eur_kwh: float = 0.0,
    site_id: str | None = None,
    contact_email: str | None = None,
    language: Literal["fr", "en"] = "fr",
) -> Site:
    """Save a business site: location, PV system, battery, grid subscription and tariff.

    pv_azimuth_deg is a compass bearing (180 = south). tariff_id comes from the tariffs://catalog
    resource. daily_load_kwh is a typical weekday's consumption (from the electricity bill).
    Registering again with the same site_id updates the site. contact_email receives the nightly
    plan email (in `language`).
    """
    tariffs.get(tariff_id)  # fail early on an unknown tariff
    site = Site(
        site_id=site_id or _slug(name),
        name=name,
        latitude=latitude,
        longitude=longitude,
        pv=PVSystem(peak_kw=pv_peak_kw, tilt_deg=pv_tilt_deg, azimuth_deg=pv_azimuth_deg),
        battery=Battery(
            capacity_kwh=battery_capacity_kwh,
            max_charge_kw=battery_max_charge_kw,
            max_discharge_kw=battery_max_discharge_kw,
            round_trip_efficiency=battery_round_trip_efficiency,
            min_soc_pct=battery_min_soc_pct,
            allow_grid_charging=battery_allows_grid_charging,
        ),
        subscribed_kva=subscribed_kva,
        tariff_id=tariff_id,
        export_price_eur_kwh=export_price_eur_kwh,
        load_profile=load_profile,
        daily_load_kwh=daily_load_kwh,
        contact_email=contact_email or None,
        language=language,
    )
    store.save_site(site)
    return site


@tool()
def list_sites() -> list[Site]:
    """All registered sites."""
    return store.list_sites()


@tool()
def get_pv_forecast(
    site_id: str,
    day: str = "tomorrow",
    source: Literal["open-meteo", "clearsky"] = "open-meteo",
    cloud_factor: float = 1.0,
) -> PVForecast:
    """Solar production forecast for a site, in kW per 15-min slot, plus the day's total kWh.

    source='open-meteo' uses the weather forecast; 'clearsky' is an offline cloudless estimate
    scaled by cloud_factor (0-1). Falls back to clearsky if Open-Meteo is unreachable. Weather
    forecasts are stored so score_pv_forecasts can later compare them with measured PV.
    """
    site = store.get_site(site_id)
    d = _parse_day(day)
    kw, used = pv_fc.forecast_pv(site.latitude, site.longitude, site.pv, d, source, cloud_factor)
    pv_fc.record(site_id, d, kw, used)
    hourly = kw.groupby(kw.index.hour).mean()
    return PVForecast(
        site_id=site_id,
        day=d,
        source=used,
        total_kwh=round(float(kw.sum() * 0.25), 1),
        peak_kw=round(float(kw.max()), 2),
        hourly_avg_kw={f"{h:02d}:00": round(float(v), 2) for h, v in hourly.items()},
        slot_kw=[round(float(v), 3) for v in kw],
    )


@tool()
def get_tempo_colors(start: str = "today", end: str = "tomorrow") -> TempoColors:
    """EDF Tempo day colours (blue / white / red) from RTE, for a range of days (YYYY-MM-DD,
    'today' or 'tomorrow', inclusive, at most 400 days).

    Tomorrow's colour is published around 11:00 Paris time; before that it is listed as unknown.
    Data since 2014-09-01. Source: RTE, via Jour Tempo (cached locally).
    """
    s, e = _parse_day(start), _parse_day(end)
    if e < s:
        raise ValueError("end is before start")
    if (e - s).days > 400:
        raise ValueError("Ask for at most 400 days at a time")
    days = [s + timedelta(days=i) for i in range((e - s).days + 1)]
    found, notes = tempo_src.colors_for(days)
    counts = {c: sum(1 for v in found.values() if v == c) for c in ("blue", "white", "red")}
    return TempoColors(
        start=s, end=e, source=tempo_src.SOURCE,
        colors={d.isoformat(): found.get(d, "unknown") for d in days},
        counts=counts, note="; ".join(notes),
    )


@tool()
def get_spot_prices(day: str = "tomorrow") -> SpotPrices:
    """French day-ahead (spot) electricity prices for a day, per 15-min slot, in EUR/MWh.

    Published by ENTSO-E around 13:00 the day before. Needs ENTSOE_API_TOKEN (free). Returns the
    cheapest and dearest hours too. Negative prices happen on sunny, windy days.
    """
    d = _parse_day(day)
    try:
        s = entsoe_src.day_prices(d)
    except entsoe_src.SpotUnavailable as exc:
        raise ValueError(str(exc)) from None
    hourly = s.groupby(s.index.hour).mean()
    return SpotPrices(
        day=d, source=entsoe_src.SOURCE,
        mean_eur_mwh=round(float(s.mean()), 2), min_eur_mwh=round(float(s.min()), 2),
        max_eur_mwh=round(float(s.max()), 2),
        cheapest_hours=[f"{h:02d}:00" for h in hourly.nsmallest(3).index],
        dearest_hours=[f"{h:02d}:00" for h in hourly.nlargest(3).index],
        negative_slots=int((s < 0).sum()),
        hourly_avg_eur_mwh={f"{h:02d}:00": round(float(v), 2) for h, v in hourly.items()},
        slot_eur_mwh=[round(float(v), 2) for v in s],
    )


@tool()
def get_tariff(
    tariff_id: str,
    day: str = "tomorrow",
    tempo_color: tariffs.TempoColor | None = None,
    tempo_color_previous_day: tariffs.TempoColor | None = None,
) -> TariffDay:
    """Import price windows for a tariff on a given day (EUR/kWh), e.g. HP/HC hours or Tempo colours.

    For Tempo, the day's colour is looked up from RTE automatically (pass tempo_color to
    override); hours before 06:00 use the previous day's colour.
    """
    d = _parse_day(day)
    t = tariffs.get(tariff_id)
    prices, color, note = tariffs.price_day(tariff_id, d, tempo_color, tempo_color_previous_day)
    return TariffDay(
        tariff_id=tariff_id,
        name=t["name"],
        day=d,
        as_of=str(t["as_of"]),
        source=t["source"],
        tempo_color=color,
        note=note,
        windows=[PriceWindow(**w) for w in tariffs.summarize_periods(prices)],
    )


@tool()
def optimize_battery_schedule(
    pv_kw: list[float],
    load_kw: list[float],
    price_import_eur_kwh: list[float],
    battery_capacity_kwh: float,
    battery_max_charge_kw: float,
    battery_max_discharge_kw: float,
    subscribed_kw: float,
    price_export_eur_kwh: list[float] | None = None,
    initial_soc_pct: float = 50,
    battery_round_trip_efficiency: float = 0.90,
    battery_min_soc_pct: float = 10,
    battery_allows_grid_charging: bool = True,
) -> ScheduleResult:
    """Cheapest battery schedule for raw 15-min arrays (all lists the same length, kW and EUR/kWh).

    Use this to test what-if scenarios without a registered site. Returns charge/discharge
    per slot, the end-of-slot state of charge, and the cost vs the default inverter rule.
    """
    n = len(pv_kw)
    if not (len(load_kw) == len(price_import_eur_kwh) == n):
        raise ValueError("pv_kw, load_kw and price_import_eur_kwh must have the same length")
    p_exp = price_export_eur_kwh or [0.0] * n
    battery = Battery(
        capacity_kwh=battery_capacity_kwh, max_charge_kw=battery_max_charge_kw,
        max_discharge_kw=battery_max_discharge_kw, round_trip_efficiency=battery_round_trip_efficiency,
        min_soc_pct=battery_min_soc_pct, allow_grid_charging=battery_allows_grid_charging,
    )
    s0 = battery_capacity_kwh * initial_soc_pct / 100
    plan = opt.optimize(pv_kw, load_kw, price_import_eur_kwh, p_exp, battery, subscribed_kw, s0)
    base = opt.default_rule(pv_kw, load_kw, price_import_eur_kwh, p_exp, battery, s0)
    cost_plan = plan.cost_eur + opt.refill_cost(plan.soc_kwh[-1], s0, price_import_eur_kwh, battery)
    cost_default = base.cost_eur + opt.refill_cost(base.soc_kwh[-1], s0, price_import_eur_kwh, battery)
    return ScheduleResult(
        cost_with_plan_eur=round(cost_plan, 2),
        cost_default_rule_eur=round(cost_default, 2),
        savings_vs_default_eur=round(cost_default - cost_plan, 2),
        charge_kw=[round(float(x), 3) for x in plan.charge_kw],
        discharge_kw=[round(float(x), 3) for x in plan.discharge_kw],
        soc_kwh=[round(float(x), 3) for x in plan.soc_kwh],
    )


@tool()
def daily_plan(
    site_id: str,
    day: str = "tomorrow",
    tempo_color: tariffs.TempoColor | None = None,
    tempo_color_previous_day: tariffs.TempoColor | None = None,
    initial_soc_pct: float = 50,
    pv_source: Literal["open-meteo", "clearsky"] = "open-meteo",
    cloud_factor: float = 1.0,
    load_csv_path: str | None = None,
    language: Literal["en", "fr"] = "en",
    include_slots: bool = False,
) -> DailyPlan:
    """Tomorrow's battery plan for a site: when to charge and discharge, and the money it saves.

    Combines the PV forecast, a load forecast (learned from load_csv_path with columns
    timestamp,load_kw, or from 3+ weeks of synced inverter data, else the typical profile) and the site's tariff, then optimises. The plan is stored for the
    monthly report. The
    savings compare with the inverter's default self-consumption setting. Set include_slots for
    the full 15-min detail. For Tempo sites the day's colour is fetched from RTE (override with
    tempo_color); if it is not published yet, blue is assumed and tariff_note says so.
    """
    site = store.get_site(site_id)
    plan, _ = planner.build_plan(
        site, _parse_day(day), pv_source=pv_source, cloud_factor=cloud_factor,
        tempo_color=tempo_color, tempo_color_previous_day=tempo_color_previous_day,
        initial_soc_pct=initial_soc_pct, load_csv=_csv_path(load_csv_path) if load_csv_path else None,
        load_history=None if load_csv_path else planner.synced_load(site_id), language=language,
        include_slots=include_slots,
    )
    store.save_plan(plan)
    tracking.log_plan(plan, "daily_plan")
    return plan


@tool()
def get_load_forecast(site_id: str, day: str = "tomorrow", load_csv_path: str | None = None) -> LoadForecast:
    """Consumption forecast for a site in kW per 15-min slot.

    With load_csv_path (columns timestamp,load_kw; ideally 6+ weeks), a gradient-boosting model is
    backtested against "same weekday last week" on the last 14 days and the better one is used; the
    errors (WAPE, lower is better) are returned. Without it, 3+ weeks of synced inverter data are
    used if present, else the site's typical profile.
    """
    site = store.get_site(site_id)
    d = _parse_day(day)
    synced = None if load_csv_path else planner.synced_load(site_id)
    if load_csv_path or synced is not None:
        history = load_fc.read_load_csv(_csv_path(load_csv_path)) if load_csv_path else synced
        kw, report = load_fc.forecast_load(history, d)
        tracking.log_load_backtest(site_id, d, report)
    else:
        kw = load_fc.profile_load(site.load_profile, site.daily_load_kwh, d)
        report = {"method": "profile", "reason": f"no history given; '{site.load_profile}' profile scaled to "
                                                 f"{site.daily_load_kwh} kWh"}
    return LoadForecast(
        site_id=site_id, day=d, method=report["method"],
        wape_model=report.get("wape_model"), wape_baseline=report.get("wape_baseline"),
        note=report.get("reason", ""), total_kwh=round(float(kw.sum() * 0.25), 1),
        peak_kw=round(float(kw.max()), 2), slot_kw=[round(float(v), 3) for v in kw],
    )


@tool()
def estimate_savings(
    site_id: str,
    start: str,
    end: str,
    meter_csv_path: str | None = None,
    tempo_red_days: list[str] | None = None,
    tempo_white_days: list[str] | None = None,
    initial_soc_pct: float = 50,
    include_daily: bool = False,
) -> savings.SavingsReport:
    """Savings on measured data for a period (YYYY-MM-DD, inclusive), versus the inverter's default rule.

    meter_csv_path needs columns timestamp, load_kw, pv_kw (15-min or hourly); leave it out to use
    the data synced from the inverter (sync_measurements). Each day is replayed
    three ways: default rule, a plan made the evening before and then followed, and the perfect-
    knowledge optimum (upper bound). capture_rate = plan savings / perfect savings. For Tempo sites,
    the real colours are fetched from RTE; or list the red and white days yourself (others blue).
    """
    site = store.get_site(site_id)
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    red = [date.fromisoformat(x) for x in tempo_red_days or []]
    white = [date.fromisoformat(x) for x in tempo_white_days or []]
    colors_note = ""
    if tariffs.is_tempo(site.tariff_id) and tempo_red_days is None and tempo_white_days is None:
        days = [s - timedelta(days=1) + timedelta(days=i) for i in range((e - s).days + 2)]
        found, notes = tempo_src.colors_for(days)
        red = [d for d, c in found.items() if c == "red"]
        white = [d for d, c in found.items() if c == "white"]
        unknown = sum(1 for d in days[1:] if d not in found)
        colors_note = f"Tempo colours from {tempo_src.SOURCE}: {len(red)} red, {len(white)} white"
        if unknown:
            colors_note += f"; {unknown} day(s) unknown, counted as blue"
        colors_note = "; ".join([colors_note, *notes])
    spot = None
    if tariffs.is_spot(site.tariff_id):
        try:
            spot = entsoe_src.fetch_range(s, e)
        except entsoe_src.SpotUnavailable as exc:
            raise ValueError(str(exc)) from None
        colors_note = f"Day-ahead prices from {entsoe_src.SOURCE}"
    report = savings.estimate(
        site, _meter_history(site_id, meter_csv_path), s, e, red, white, initial_soc_pct, spot,
    )
    report.tariff_note = colors_note
    tracking.log_savings(report)
    if not include_daily:
        report.daily = []
    return report


@tool()
def score_pv_forecasts(
    site_id: str,
    start: str,
    end: str,
    meter_csv_path: str | None = None,
    day_ahead_only: bool = True,
    include_daily: bool = False,
) -> pv_score.PVScoreReport:
    """How good were the stored PV forecasts? Compares them with measured PV (YYYY-MM-DD, inclusive).

    meter_csv_path needs columns timestamp, pv_kw (load_kw too); leave it out to use synced inverter
    data. Uses the
    last forecast issued before each day began. Reports energy bias, error in % of peak power, and
    skill against "same as yesterday". A steady bias usually means the site's PV settings are off.
    """
    site = store.get_site(site_id)
    report = pv_score.score(site, _meter_history(site_id, meter_csv_path), date.fromisoformat(start),
                            date.fromisoformat(end), day_ahead_only)
    tracking.log_pv_score(report)
    if not include_daily:
        report.daily = []
    return report


@tool()
def connect_solaredge(site_id: str, solaredge_site_id: str, api_key: str) -> ConnectResult:
    """Link a registered site to its SolarEdge monitoring account (read-only), so measured PV and
    consumption can be synced instead of sending CSV files.

    The owner or installer creates the API key in the SolarEdge portal (Admin > Site Access >
    API Access). The key is checked, stored on the server and never shown again.
    """
    site = store.get_site(site_id)
    try:
        details = solaredge_src.site_details(solaredge_site_id, api_key)
    except solaredge_src.SolarEdgeError as exc:
        raise ValueError(str(exc)) from None
    store.save_credentials(site_id, "solaredge", solaredge_site_id, api_key)
    note = ""
    if details.get("peak_kw") and abs(details["peak_kw"] - site.pv.peak_kw) > 0.1 * site.pv.peak_kw:
        note = (f"SolarEdge says {details['peak_kw']} kWp but the site is registered with "
                f"{site.pv.peak_kw} kWp: re-register it with the right size.")
    return ConnectResult(site_id=site_id, solaredge_site=details, connected=True, note=note)


@tool()
def sync_measurements(site_id: str, start: str | None = None, end: str = "yesterday") -> SyncResult:
    """Download measured 15-min PV and consumption from the site's inverter (SolarEdge) and keep it.

    start defaults to the day after the last synced day (or 28 days back the first time); end
    defaults to yesterday. Synced data is then used automatically by estimate_savings,
    score_pv_forecasts and the load forecast. SolarEdge allows 300 requests a day; one request
    covers 28 days.
    """
    store.get_site(site_id)
    se_id, key = store.get_credentials(site_id, "solaredge")
    today = datetime.now(TZ).date()
    e = today - timedelta(days=1) if end in ("", "yesterday") else _parse_day(end)
    if start:
        s = _parse_day(start)
    else:
        have = store.get_measurements(site_id)
        s = (have.index[-1].date() + timedelta(days=1)) if len(have) else e - timedelta(days=27)
    if s > e:
        return SyncResult(site_id=site_id, start=s, end=e, synced_slots=0, note="Already up to date")
    if (e - s).days > 400:
        raise ValueError("Sync at most 400 days at a time")
    try:
        df = solaredge_src.fetch_power(se_id, key, s, e)
    except solaredge_src.SolarEdgeError as exc:
        raise ValueError(str(exc)) from None
    n = store.save_measurements(site_id, df) if len(df) else 0
    has_load = "load_kw" in df and df["load_kw"].notna().any()
    return SyncResult(
        site_id=site_id, start=s, end=e, synced_slots=n,
        pv_kwh=round(float(df["pv_kw"].sum() * 0.25), 1) if "pv_kw" in df else 0.0,
        load_kwh=round(float(df["load_kw"].sum() * 0.25), 1) if has_load else None,
        note="" if has_load else ("No consumption data: the site has no consumption meter on SolarEdge, "
                                  "so savings need a load CSV from the utility meter (Linky)."),
    )


@tool()
def preview_plan_email(site_id: str, day: str = "tomorrow") -> EmailPreview:
    """Show the nightly email a site would get for a day (subject and text), without sending it.
    Uses the site's language and contact_email; the plan uses synced inverter load if available."""
    site = store.get_site(site_id)
    plan, _ = planner.build_plan(site, _parse_day(day), load_history=planner.synced_load(site_id),
                                 language=site.language)
    msg = notify.render(plan, site)
    return EmailPreview(to=site.contact_email, subject=str(msg["Subject"]),
                        text=msg.get_body(("plain",)).get_content())


MAX_UPLOAD_BYTES = 20 * 1024 * 1024


@tool()
def upload_csv(site_id: str, name: str, csv_text: str) -> UploadResult:
    """Save a CSV (meter or load history) on the server for a site, and return the path to pass as
    meter_csv_path or load_csv_path. Use this with the hosted server, which cannot read your disk.

    name: a short file name such as "meter-2026-11". The text must have a header row with a
    timestamp column (plus load_kw and/or pv_kw).
    """
    store.get_site(site_id)  # must exist
    if len(csv_text.encode()) > MAX_UPLOAD_BYTES:
        raise ValueError("CSV is larger than 20 MB: send one month at a time")
    header = csv_text.lstrip().split("\n", 1)[0].lower()
    if "timestamp" not in header:
        raise ValueError("The first line must be a header with a 'timestamp' column")
    folder = _data_dir() / _slug(site_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{_slug(name)}.csv"
    path.write_text(csv_text)
    rows = csv_text.strip().count("\n")
    return UploadResult(path=f"{_slug(site_id)}/{path.name}", rows=rows)


@mcp.resource("tariffs://catalog", name="tariff_catalog", mime_type="application/json")
def tariff_catalog() -> str:
    """Tariffs the server knows, with their prices, hours, source and as-of date."""
    return json.dumps(tariffs.catalog(), indent=2, default=str)


@mcp.resource("sites://{site_id}", name="site", mime_type="application/json")
def site_resource(site_id: str) -> str:
    """A registered site's settings."""
    return store.get_site(site_id).model_dump_json(indent=2)


@mcp.resource("plans://{site_id}/{day}", name="stored_plan", mime_type="application/json")
def plan_resource(site_id: str, day: str) -> str:
    """A daily plan stored when daily_plan ran (day = YYYY-MM-DD)."""
    return store.get_plan(site_id, day).model_dump_json(indent=2)


@mcp.prompt()
def explain_plan(site_id: str, language: str = "fr") -> str:
    """Write tomorrow's plan as a short message for the site manager."""
    return (
        f"Call daily_plan for site '{site_id}' with language='{language}'. Then write a message of at most "
        f"6 lines for the site manager, in {'French' if language == 'fr' else 'English'}: what to do with the "
        "battery and heavy equipment tomorrow, and the euros it saves versus the default setting. Plain "
        "words, no jargon, no mention of AI or optimisation."
    )


@mcp.prompt()
def savings_checkup(site_id: str) -> str:
    """Estimate what a site's current battery setting leaves on the table over a week."""
    return (
        f"For site '{site_id}', call daily_plan for each of the next 7 days (use pv_source='clearsky' if "
        "Open-Meteo is unavailable). Sum savings_vs_default_eur, then extrapolate to a year with a clear "
        "caveat that winter and summer differ. Present: the weekly total, the yearly estimate as a range, "
        "the two biggest drivers (e.g. off-peak grid charging, evening discharge), and one sentence on "
        "the method."
    )


@mcp.prompt()
def monthly_report(site_id: str, month: str, meter_csv_path: str = "", language: str = "fr") -> str:
    """Monthly savings report for a customer (month = YYYY-MM). Leave meter_csv_path empty for a
    site connected to its inverter."""
    lang = "French" if language == "fr" else "English"
    data = (f"with meter_csv_path='{meter_csv_path}'" if meter_csv_path else
            "without meter_csv_path (first call sync_measurements for the site so the month is complete)")
    return (
        f"Write the monthly savings report for site '{site_id}' for {month}, in {lang}. Call estimate_savings "
        f"{data}, start = the first day of {month} and end = its last day, "
        "include_daily=true (Tempo colours are fetched automatically). "
        "Structure: 1) headline: euros saved versus the default setting this month; 2) a short table of "
        "weekly totals; 3) the best day and why; 4) how much of the possible saving was captured "
        "(capture_rate) and one concrete tip to capture more; 5) one line on the method. Plain words, no "
        "jargon, no mention of AI or optimisation. Under 250 words."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Solar + battery advisor MCP server")
    parser.add_argument("--http", action="store_true", help="Serve over Streamable HTTP instead of stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--nightly", action="store_true",
                        help="Plan tomorrow for every site with a contact email, send the emails, and exit")
    parser.add_argument("--no-auth", action="store_true",
                        help="Allow HTTP without SOLAR_ADVISOR_TOKENS on a non-local address (not recommended)")
    args = parser.parse_args()
    if args.nightly:
        for r in notify.nightly():
            print(r.model_dump_json())
        return
    if not args.http:
        mcp.run()
        return

    import uvicorn

    from advisor import http

    tokens = http.tokens_from_env()
    if not tokens and not http.is_loopback(args.host) and not args.no_auth:
        parser.error("Refusing to serve on a public address without SOLAR_ADVISOR_TOKENS "
                     "(comma-separated bearer tokens). Use --no-auth to override.")
    if not http.is_loopback(args.host):
        os.environ.setdefault("SOLAR_ADVISOR_RESTRICT_PATHS", "1")
    public = [h.strip() for h in os.environ.get("SOLAR_ADVISOR_PUBLIC_HOSTS", "").split(",") if h.strip()]
    app = http.build_app(args.host, tokens, public)
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=True, forwarded_allow_ips="*")
