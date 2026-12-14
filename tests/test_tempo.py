from datetime import date, datetime, timedelta

import anyio
import httpx
from mcp import Client

from advisor import store, tariffs
from advisor.models import TZ
from advisor.server import mcp
from advisor.sources import tempo

TODAY = datetime.now(TZ).date()

# Shape like jourtempo.fr tempo.json: nested objects with date + code; tomorrow may be unknown.
RECENT = {
    "hier": {"date": (TODAY - timedelta(days=1)).isoformat(), "code": "bleu"},
    "aujourdhui": {"date": TODAY.isoformat(), "code": "blanc"},
    "demain": {"date": (TODAY + timedelta(days=1)).isoformat(), "code": "inconnu"},
    "perime_apres": "2099-01-01T12:00:00+01:00",
}
HISTORY = "date,couleur,saison\n2026-01-07,rouge,2025-2026\n2026-01-08,blanc,2025-2026\n2026-01-09,bleu,2025-2026\n"


def mock_client(calls: list[str]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("tempo.json"):
            return httpx.Response(200, json=RECENT)
        if request.url.path.endswith("tempo-historique.csv"):
            return httpx.Response(200, text=HISTORY)
        return httpx.Response(404)
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_normalize():
    assert tempo.normalize("Rouge") == "red"
    assert tempo.normalize("TEMPO_BLANC") == "white"
    assert tempo.normalize(1) == "blue"
    assert tempo.normalize("inconnu") is None
    assert tempo.normalize(None) is None


def test_parse_json_skips_unknown_days():
    out = tempo.parse_json(RECENT)
    assert out == {TODAY - timedelta(days=1): "blue", TODAY: "white"}


def test_parse_csv():
    assert tempo.parse_csv(HISTORY)[date(2026, 1, 7)] == "red"


def test_fetch_caches_and_uses_history(monkeypatch):
    monkeypatch.setenv("SOLAR_ADVISOR_TEMPO", "on")
    calls: list[str] = []
    with mock_client(calls) as c:
        found, notes = tempo.colors_for([TODAY, TODAY + timedelta(days=1), date(2026, 1, 7)], client=c)
    assert found == {TODAY: "white", date(2026, 1, 7): "red"}
    assert len(calls) == 2 and not notes
    # Cached now: a known day needs no network at all.
    monkeypatch.setenv("SOLAR_ADVISOR_TEMPO", "off")
    assert tempo.colors_for([date(2026, 1, 8)])[0] == {date(2026, 1, 8): "white"}


def test_service_down_is_reported(monkeypatch):
    monkeypatch.setenv("SOLAR_ADVISOR_TEMPO", "on")
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as c:
        found, notes = tempo.colors_for([TODAY], client=c)
    assert found == {} and "unavailable" in notes[0]


def test_resolve_tempo_uses_cache_and_falls_back_to_blue():
    store.save_tempo_colors({date(2026, 1, 7): "red", date(2026, 1, 6): "white"})
    assert tariffs.resolve_tempo("edf_tempo", date(2026, 1, 7))[:2] == ("red", "white")
    color, prev, note = tariffs.resolve_tempo("edf_tempo", date(2026, 3, 3))
    assert (color, prev) == ("blue", "blue") and "assumed blue" in note
    assert tariffs.resolve_tempo("edf_tempo", date(2026, 3, 3), "red")[:2] == ("red", "red")
    assert tariffs.resolve_tempo("edf_hphc_night", date(2026, 3, 3)) == ("blue", "blue", "")


def test_tools_use_cached_colours():
    store.save_tempo_colors({date(2026, 1, 7): "red", date(2026, 1, 6): "blue"})

    async def run():
        async with Client(mcp) as c:
            r = await c.call_tool("get_tempo_colors", {"start": "2026-01-06", "end": "2026-01-08"})
            out = r.structured_content
            assert out["colors"] == {"2026-01-06": "blue", "2026-01-07": "red", "2026-01-08": "unknown"}
            assert out["counts"]["red"] == 1

            r = await c.call_tool("get_tariff", {"tariff_id": "edf_tempo", "day": "2026-01-07"})
            t = r.structured_content
            assert t["tempo_color"] == "red"
            assert any(w["period"] == "HP red" for w in t["windows"])

    anyio.run(run)
