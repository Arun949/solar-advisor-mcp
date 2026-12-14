"""The advice pipeline, free of MCP code: forecasts + tariff -> optimiser -> plan.

The MCP server, a nightly job or a notebook all call `build_plan`.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

import numpy as np

from advisor import optimize, report, tariffs
from advisor.forecast import load as load_fc
from advisor.forecast import pv as pv_fc
from advisor.models import SLOT_HOURS, DailyPlan, Site, SlotPlan


def build_plan(
    site: Site,
    day: date,
    pv_source: Literal["open-meteo", "clearsky"] = "open-meteo",
    cloud_factor: float = 1.0,
    tempo_color: tariffs.TempoColor | None = None,
    tempo_color_previous_day: tariffs.TempoColor | None = None,
    initial_soc_pct: float = 50.0,
    load_csv: str | None = None,
    language: Literal["en", "fr"] = "en",
    include_slots: bool = False,
) -> tuple[DailyPlan, str]:
    """Plan for one site and day. Returns the plan and the PV source actually used."""
    pv_kw, pv_used = pv_fc.forecast_pv(site.latitude, site.longitude, site.pv, day, pv_source, cloud_factor)
    if load_csv:
        load_kw, _ = load_fc.forecast_load(load_fc.read_load_csv(load_csv), day)
    else:
        load_kw = load_fc.profile_load(site.load_profile, site.daily_load_kwh, day)
    color, color_prev, tariff_note = tariffs.resolve_tempo(
        site.tariff_id, day, tempo_color, tempo_color_previous_day)
    prices = tariffs.slot_prices(site.tariff_id, day, color, color_prev)

    pv, ld, p_imp = pv_kw.to_numpy(), load_kw.to_numpy(), prices["price"].to_numpy()
    p_exp = np.full(len(pv), site.export_price_eur_kwh)
    s0 = site.battery.capacity_kwh * initial_soc_pct / 100

    plan = optimize.optimize(pv, ld, p_imp, p_exp, site.battery, site.subscribed_kva, s0)
    base = optimize.default_rule(pv, ld, p_imp, p_exp, site.battery, s0)
    # Compare at equal end-of-day charge: each schedule pays to refill what it drew (or is credited for extra).
    cost_plan = plan.cost_eur + optimize.refill_cost(plan.soc_kwh[-1], s0, p_imp, site.battery)
    cost_default = base.cost_eur + optimize.refill_cost(base.soc_kwh[-1], s0, p_imp, site.battery)
    cost_none = optimize.no_battery_cost(pv, ld, p_imp, p_exp)

    blocks = report.blocks(prices.index, plan.charge_kw, plan.discharge_kw, pv, ld)
    summary = report.summary_text(site.name, day.isoformat(), blocks, cost_plan, cost_default, language)
    is_tempo = tariffs.is_tempo(site.tariff_id)
    if is_tempo:
        fr = {"blue": "bleu", "white": "blanc", "red": "rouge"}
        summary = (f"Jour Tempo {fr[color]}. " if language == "fr" else f"Tempo {color} day. ") + summary

    slots = None
    if include_slots:
        slots = [
            SlotPlan(
                start=ts.to_pydatetime(), pv_kw=round(pv[i], 3), load_kw=round(ld[i], 3),
                price_import=float(p_imp[i]), price_export=float(p_exp[i]),
                charge_kw=round(plan.charge_kw[i], 3), discharge_kw=round(plan.discharge_kw[i], 3),
                grid_import_kw=round(plan.grid_import_kw[i], 3), grid_export_kw=round(plan.grid_export_kw[i], 3),
                soc_kwh=round(plan.soc_kwh[i], 3),
            )
            for i, ts in enumerate(prices.index)
        ]

    return DailyPlan(
        site_id=site.site_id,
        day=day,
        tariff_id=site.tariff_id,
        pv_source=pv_used,
        tempo_color=color if is_tempo else None,
        tariff_note=tariff_note,
        cost_with_plan_eur=round(cost_plan, 2),
        cost_default_rule_eur=round(cost_default, 2),
        cost_no_battery_eur=round(cost_none, 2),
        savings_vs_default_eur=round(cost_default - cost_plan, 2),
        pv_kwh=round(float(pv.sum() * SLOT_HOURS), 1),
        load_kwh=round(float(ld.sum() * SLOT_HOURS), 1),
        blocks=blocks,
        summary=summary,
        slots=slots,
    ), pv_used
