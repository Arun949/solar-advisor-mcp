import email
from datetime import date

import anyio
import httpx
import pytest
from mcp import Client

from advisor import http, notify, store
from advisor.models import Battery, PVSystem, Site
from advisor.server import mcp

DAY = date(2026, 12, 16)


def site(site_id: str, email_to: str | None, language: str = "fr") -> Site:
    return Site(site_id=site_id, name=f"Atelier {site_id}", latitude=46.67, longitude=-1.43,
                pv=PVSystem(peak_kw=36), battery=Battery(capacity_kwh=40, max_charge_kw=15, max_discharge_kw=15),
                subscribed_kva=36, tariff_id="edf_hphc_night", daily_load_kwh=180,
                contact_email=email_to, language=language)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def no_network(*a, **k):
        raise httpx.ConnectError("offline in tests")

    monkeypatch.setattr("advisor.sources.open_meteo.fetch_tilted_irradiance", no_network)
    monkeypatch.setenv("SOLAR_ADVISOR_OUTBOX", str(tmp_path / "outbox"))
    monkeypatch.delenv("SMTP_HOST", raising=False)


def test_nightly_saves_to_outbox_without_smtp(tmp_path):
    store.save_site(site("a", "owner@example.com"))
    store.save_site(site("b", None))
    results = {r.site_id: r for r in notify.nightly(DAY)}
    assert results["a"].status == "saved" and results["b"].status == "skipped"
    files = list((tmp_path / "outbox").glob("*.eml"))
    assert len(files) == 1
    msg = email.message_from_bytes(files[0].read_bytes())
    assert msg["To"] == "owner@example.com" and "Plan batterie" in msg["Subject"]
    assert store.get_plan("a", DAY.isoformat()).day == DAY


def test_english_and_rough_forecast_warning():
    store.save_site(site("en", "x@example.com", "en"))
    (r,) = notify.nightly(DAY, ["en"])
    plan = store.get_plan("en", DAY.isoformat())
    text = notify.render(plan, site("en", "x@example.com", "en")).get_body(("plain",)).get_content()
    assert "Battery plan" in text and "Rough solar forecast" in text and "Advice only" in text
    assert r.status == "saved"


def test_smtp_send(monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent["host"] = (host, port)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, context):
            sent["tls"] = True

        def login(self, u, p):
            sent["login"] = u

        def send_message(self, msg):
            sent["to"] = msg["To"]

    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USER", "me")
    store.save_site(site("a", "owner@example.com"))
    (r,) = notify.nightly(DAY, ["a"])
    assert r.status == "sent" and sent == {"host": ("smtp.example.com", 587), "tls": True, "login": "me",
                                           "to": "owner@example.com"}


def test_one_broken_site_does_not_stop_others(monkeypatch):
    store.save_site(site("a", "a@example.com"))
    store.save_site(site("b", "b@example.com"))
    real = notify.planner.build_plan

    def flaky(s, *a, **k):
        if s.site_id == "a":
            raise RuntimeError("boom")
        return real(s, *a, **k)

    monkeypatch.setattr(notify.planner, "build_plan", flaky)
    results = {r.site_id: r.status for r in notify.nightly(DAY)}
    assert results == {"a": "failed", "b": "saved"}


def test_admin_endpoint_needs_admin_token(monkeypatch):
    monkeypatch.setenv("SOLAR_ADVISOR_ADMIN_TOKEN", "adm1n")
    store.save_site(site("a", "owner@example.com"))
    app = http.build_app("127.0.0.1", ["pilot-token"])

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as c:
            r = await c.post("/admin/nightly", headers={"Authorization": "Bearer pilot-token"})
            assert r.status_code == 401
            r = await c.post(f"/admin/nightly?day={DAY.isoformat()}", headers={"Authorization": "Bearer adm1n"})
            assert r.status_code == 200
            assert r.json()["results"][0]["status"] == "saved"

    anyio.run(run)


def test_preview_tool():
    store.save_site(site("a", "owner@example.com"))

    async def run():
        async with Client(mcp) as c:
            r = await c.call_tool("preview_plan_email", {"site_id": "a", "day": DAY.isoformat()})
            assert not r.is_error, r.content
            out = r.structured_content
            assert out["to"] == "owner@example.com" and "Plan batterie" in out["subject"]

    anyio.run(run)
