import pytest


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setenv("SOLAR_ADVISOR_DB", str(tmp_path / "advisor.sqlite3"))
    # Never hit the network in tests.
    monkeypatch.setenv("OPEN_METEO_API_KEY", "")
    # Tempo colours: cache only, unless a test passes its own mock client.
    monkeypatch.setenv("SOLAR_ADVISOR_TEMPO", "off")
    monkeypatch.setenv("ENTSOE_API_TOKEN", "")
