import numpy as np

from advisor import optimize
from advisor.models import Battery

N = 96
BAT = Battery(capacity_kwh=20, max_charge_kw=10, max_discharge_kw=10, round_trip_efficiency=0.9, min_soc_pct=10)


def hphc_prices(hc=0.15, hp=0.25):
    p = np.full(N, hp)
    p[:24] = hc  # 00:00-06:00
    p[88:] = hc  # 22:00-24:00
    return p


def evening_load():
    load = np.full(N, 2.0)
    load[72:84] = 12.0  # 18:00-21:00 peak
    return load


def test_flat_price_and_no_solar_gives_no_savings():
    load = np.full(N, 5.0)
    price = np.full(N, 0.2)
    plan = optimize.optimize(np.zeros(N), load, price, np.zeros(N), BAT, 36, initial_soc_kwh=10,
                             end_at_least_start=True)
    assert plan.cost_eur >= optimize.no_battery_cost(np.zeros(N), load, price, np.zeros(N)) - 1e-6


def test_charges_off_peak_and_beats_default_rule():
    load, price = evening_load(), hphc_prices()
    plan = optimize.optimize(np.zeros(N), load, price, np.zeros(N), BAT, 36, initial_soc_kwh=2)
    base = optimize.default_rule(np.zeros(N), load, price, np.zeros(N), BAT, 2)
    assert plan.charge_kw[:24].sum() > 0  # buys cheap energy at night
    assert plan.discharge_kw[24:88].sum() > 0  # uses it during peak hours
    assert plan.cost_eur < base.cost_eur


def test_soc_stays_within_bounds_and_ends_at_least_as_full():
    pv = np.zeros(N)
    pv[40:64] = 15.0
    plan = optimize.optimize(pv, evening_load(), hphc_prices(), np.zeros(N), BAT, 36, initial_soc_kwh=10,
                             end_at_least_start=True)
    assert plan.soc_kwh.min() >= 2 - 1e-6 and plan.soc_kwh.max() <= 20 + 1e-6
    assert plan.soc_kwh[-1] >= 10 - 1e-6


def test_full_battery_is_not_refilled_from_grid_just_to_end_full():
    """Regression: a battery full of free solar used to pay to refill itself by the end of the day."""
    load = np.full(N, 3.0)
    plan = optimize.optimize(np.zeros(N), load, hphc_prices(), np.zeros(N), BAT, 36, initial_soc_kwh=20)
    assert plan.discharge_kw[24:88].sum() > 0  # uses the stored energy in peak hours
    assert plan.soc_kwh[-1] < 20 - 1  # and does not buy it all back the same night


def test_no_grid_charging_when_inverter_forbids_it():
    bat = BAT.model_copy(update={"allow_grid_charging": False})
    plan = optimize.optimize(np.zeros(N), evening_load(), hphc_prices(), np.zeros(N), bat, 36, initial_soc_kwh=2)
    assert plan.charge_kw.sum() < 1e-6


def test_battery_shaves_load_above_subscribed_power():
    load = np.full(N, 5.0)
    load[60:64] = 15.0  # one hour at 15 kW with a 9 kVA subscription
    plan = optimize.optimize(np.zeros(N), load, np.full(N, 0.2), np.zeros(N), BAT, 9, initial_soc_kwh=15)
    assert plan.grid_import_kw.max() <= 9 + 1e-6


def test_default_rule_stores_solar_surplus():
    pv = np.zeros(N)
    pv[40:56] = 8.0
    base = optimize.default_rule(pv, np.full(N, 2.0), np.full(N, 0.2), np.zeros(N), BAT, 2)
    assert base.charge_kw[40:56].sum() > 0 and base.discharge_kw[56:].sum() > 0
