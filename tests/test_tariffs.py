from datetime import date

from advisor import tariffs
from advisor.models import day_slots


def test_day_has_96_slots_and_dst_days_differ():
    assert len(day_slots(date(2026, 12, 16))) == 96
    assert len(day_slots(date(2027, 3, 28))) == 92  # clocks go forward
    assert len(day_slots(date(2026, 10, 25))) == 100  # clocks go back


def test_hphc_night_window_wraps_midnight():
    p = tariffs.slot_prices("edf_hphc_night", date(2026, 12, 16))
    assert p.loc["2026-12-16 23:00"]["period"] == "HC"
    assert p.loc["2026-12-16 05:45"]["period"] == "HC"
    assert p.loc["2026-12-16 06:00"]["period"] == "HP"
    assert p.loc["2026-12-16 21:45"]["period"] == "HP"


def test_tempo_uses_previous_colour_before_6am():
    p = tariffs.slot_prices("edf_tempo", date(2026, 12, 16), tempo_color="red", tempo_color_previous_day="blue")
    assert p.loc["2026-12-16 05:00"]["period"] == "HC blue"
    assert p.loc["2026-12-16 07:00"]["period"] == "HP red"
    assert p.loc["2026-12-16 07:00"]["price"] > 0.5


def test_summarize_periods_covers_the_day():
    w = tariffs.summarize_periods(tariffs.slot_prices("edf_hphc_midday", date(2026, 12, 16)))
    assert w[0]["start"] == "00:00" and w[-1]["end"] == "24:00"
    assert [x["period"] for x in w] == ["HP", "HC", "HP", "HC", "HP"]
