"""Savings on actual data: replay a period day by day and compare with the inverter's default rule.

Three schedules run on the same measured load and PV, with the battery's charge carried from
one day to the next:

- default: the inverter's self-consumption rule (what the site does today)
- plan: a plan made the evening before (load forecast from history, PV assumed known because
  past weather forecasts are not stored yet), then followed on the real data
- perfect: one optimisation over the whole period with full knowledge of load and solar: the
  best the battery could have done (a practical upper bound)
"""

from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
from pydantic import BaseModel

from advisor import optimize, tariffs
from advisor.forecast import load as load_fc
from advisor.models import SLOT_HOURS, Battery, Site, day_slots


class DaySavings(BaseModel):
    day: date
    load_kwh: float
    pv_kwh: float
    cost_no_battery_eur: float
    cost_default_eur: float
    cost_plan_eur: float
    cost_perfect_eur: float


class SavingsReport(BaseModel):
    site_id: str
    start: date
    end: date
    days: int
    cost_no_battery_eur: float
    cost_default_eur: float
    cost_plan_eur: float
    cost_perfect_eur: float
    savings_plan_vs_default_eur: float
    savings_perfect_vs_default_eur: float
    capture_rate: float | None
    load_forecast_method: str
    method: str
    tariff_note: str = ""
    daily: list[DaySavings]


def follow_plan(
    planned: optimize.Schedule, pv, load, battery: Battery, s0: float, planned_load=None
) -> optimize.Schedule:
    """Run a day on real data the way a site manager would follow the plan.

    The plan gives two instructions: when to charge from the grid, and how much charge to keep in
    reserve (its state-of-charge curve). Otherwise the battery behaves like the default setting:
    it stores solar surplus and covers load, but never dips below the plan's reserve for that slot.
    This keeps forecast errors from wasting energy that the plan was saving for a pricier hour.
    """
    eta = np.sqrt(battery.round_trip_efficiency)
    smin = battery.capacity_kwh * battery.min_soc_pct / 100
    smax = battery.capacity_kwh * battery.max_soc_pct / 100
    n = len(pv)
    c, d, gi, ge, s = (np.zeros(n) for _ in range(5))
    plan_load = load if planned_load is None else planned_load
    soc = s0
    for t in range(n):
        net = load[t] - pv[t]
        # Part of the planned charge that the plan expected to take from the grid, not from solar.
        planned_grid_charge = max(planned.charge_kw[t] - max(pv[t] - plan_load[t], 0.0), 0.0)
        room = max(smax - soc, 0.0) / (eta * SLOT_HOURS)
        if net < 0:  # solar surplus: store it, plus any planned grid charging
            want = -net + (planned_grid_charge if battery.allow_grid_charging else 0.0)
            c[t] = min(want, battery.max_charge_kw, room)
        else:
            if planned_grid_charge > 1e-6 and battery.allow_grid_charging:
                c[t] = min(planned_grid_charge, battery.max_charge_kw, room)
            else:
                floor = max(smin, min(float(planned.soc_kwh[t]), smax))
                avail = max(soc - floor, 0.0) * eta / SLOT_HOURS
                d[t] = min(net, battery.max_discharge_kw, avail)
        grid = net + c[t] - d[t]
        gi[t], ge[t] = max(grid, 0.0), max(-grid, 0.0)
        soc += (eta * c[t] - d[t] / eta) * SLOT_HOURS
        s[t] = soc
    return optimize.Schedule(c, d, gi, ge, s, 0.0)


def estimate(
    site: Site,
    history: pd.DataFrame,
    start: date,
    end: date,
    tempo_red_days: list[date] | None = None,
    tempo_white_days: list[date] | None = None,
    initial_soc_pct: float = 50.0,
    spot_eur_mwh: pd.Series | None = None,
) -> SavingsReport:
    """Replay [start, end] on measured data (`history` has columns load_kw and pv_kw)."""
    red, white = set(tempo_red_days or []), set(tempo_white_days or [])

    def colour(d: date) -> str:
        return "red" if d in red else "white" if d in white else "blue"

    load_hist = history["load_kw"]
    s0 = site.battery.capacity_kwh * initial_soc_pct / 100
    soc = {"default": s0, "plan": s0}
    series: list[tuple] = []
    # Choose the load forecast once, by backtesting on the history before the period.
    before = load_hist[load_hist.index.date < start]
    _, choice = load_fc.forecast_load(before, start) if len(before) else (None, {"method": "last_week"})
    model = load_fc.fit_model(before, start) if choice["method"] == "model" else None
    rows: list[DaySavings] = []
    methods: set[str] = set()
    d = start
    while d <= end:
        idx = day_slots(d)
        day_data = history.reindex(idx)
        if day_data.isna().any().any():
            d += timedelta(days=1)
            continue
        load, pv = day_data["load_kw"].to_numpy(), day_data["pv_kw"].to_numpy()
        price = tariffs.slot_prices(site.tariff_id, d, colour(d), colour(d - timedelta(days=1)),
                                    spot_eur_mwh)["price"].to_numpy()
        if np.isnan(price).any():  # spot tariff and no price for this day
            d += timedelta(days=1)
            continue
        p_exp = np.full(len(idx), site.export_price_eur_kwh)

        def cost(s: optimize.Schedule, price=price, p_exp=p_exp) -> float:
            return optimize.bill(s.grid_import_kw, s.grid_export_kw, price, p_exp)

        default = optimize.default_rule(pv, load, price, p_exp, site.battery, soc["default"])

        past = load_hist[load_hist.index.date < d]
        try:
            if model is not None:
                load_forecast = load_fc.predict(model, past, d)
                methods.add("model")
            else:
                load_forecast = load_fc.last_week_load(past, d)
                methods.add("last_week")
            planned_load = load_forecast.to_numpy()
            plan = optimize.optimize(pv, planned_load, price, p_exp, site.battery,
                                     site.subscribed_kva, soc["plan"])
        except ValueError:  # not enough history yet: follow the default rule that day
            methods.add("default (no history)")
            planned_load = load
            plan = optimize.default_rule(pv, load, price, p_exp, site.battery, soc["plan"])
        followed = follow_plan(plan, pv, load, site.battery, soc["plan"], planned_load)

        soc = {"default": default.soc_kwh[-1], "plan": followed.soc_kwh[-1]}
        series.append((pv, load, price, p_exp))
        rows.append(DaySavings(
            day=d,
            load_kwh=round(float(load.sum() * SLOT_HOURS), 1),
            pv_kwh=round(float(pv.sum() * SLOT_HOURS), 1),
            cost_no_battery_eur=round(optimize.no_battery_cost(pv, load, price, p_exp), 2),
            cost_default_eur=round(cost(default), 2),
            cost_plan_eur=round(cost(followed), 2),
            cost_perfect_eur=0.0,  # filled in below
        ))
        d += timedelta(days=1)

    if not rows:
        raise ValueError("No complete days of data in the requested period")

    # Perfect knowledge: one optimisation over the whole period, so it can also shift energy between days.
    pv_all, load_all, price_all, exp_all = (np.concatenate([x[i] for x in series]) for i in range(4))
    perfect = optimize.optimize(pv_all, load_all, price_all, exp_all, site.battery, site.subscribed_kva, s0,
                                end_at_least_start=True)
    pos = 0
    for row, (pv, _, price_d, exp_d) in zip(rows, series, strict=True):
        sl = slice(pos, pos + len(pv))
        row.cost_perfect_eur = round(optimize.bill(perfect.grid_import_kw[sl], perfect.grid_export_kw[sl],
                                                   price_d, exp_d), 2)
        pos += len(pv)
    soc["perfect"] = float(perfect.soc_kwh[-1])

    # Value the batteries' final charge equally: refill any shortfall vs the default run at the cheapest price.
    last_price = float(np.min(series[-1][2]))  # last replayed day (skipped days have no prices)
    eff = site.battery.round_trip_efficiency

    def end_adjust(name: str) -> float:
        return max(soc["default"] - soc[name], 0.0) / eff * last_price - \
            max(soc[name] - soc["default"], 0.0) * eff * last_price

    total = {k: sum(getattr(r, f"cost_{k}_eur") for r in rows) for k in ("no_battery", "default", "plan", "perfect")}
    total["plan"] += end_adjust("plan")
    total["perfect"] += end_adjust("perfect")
    sav_plan = total["default"] - total["plan"]
    sav_perfect = total["default"] - total["perfect"]
    return SavingsReport(
        site_id=site.site_id,
        start=rows[0].day,
        end=rows[-1].day,
        days=len(rows),
        cost_no_battery_eur=round(total["no_battery"], 2),
        cost_default_eur=round(total["default"], 2),
        cost_plan_eur=round(total["plan"], 2),
        cost_perfect_eur=round(total["perfect"], 2),
        savings_plan_vs_default_eur=round(sav_plan, 2),
        savings_perfect_vs_default_eur=round(sav_perfect, 2),
        capture_rate=round(sav_plan / sav_perfect, 3) if sav_perfect > 0.01 else None,
        load_forecast_method=", ".join(sorted(methods)),
        method=("Each day was replayed on measured load and solar. Default = the inverter's self-consumption "
                "rule. Plan = a plan made the evening before from a load forecast (solar assumed known), then "
                "followed. Perfect = best possible with full knowledge of the whole period. Battery charge carries over between "
                "days; any difference in final charge is valued at the cheapest price."),
        daily=rows,
    )
