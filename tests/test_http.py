import socket
import threading
import time

import anyio
import httpx
import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver.exceptions import ToolError

from advisor import http, server, store
from advisor.models import Battery, PVSystem, Site

SITE = Site(site_id="h", name="H", latitude=46.67, longitude=-1.43, pv=PVSystem(peak_kw=36),
            battery=Battery(capacity_kwh=40, max_charge_kw=15, max_discharge_kw=15), subscribed_kva=36,
            tariff_id="edf_hphc_night", daily_load_kwh=180)


def test_bearer_auth_blocks_without_token():
    app = http.build_app("127.0.0.1", ["s3cret", "other"])

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as c:
            r = await c.get("/healthz")
            assert r.status_code == 200 and r.json()["status"] == "ok"
            r = await c.post("/mcp", json={})
            assert r.status_code == 401 and "Bearer" in r.headers["www-authenticate"]
            r = await c.post("/mcp", json={}, headers={"Authorization": "Bearer wrong"})
            assert r.status_code == 401
            r = await c.post("/mcp", json={}, headers={"Authorization": "Basic s3cret"})
            assert r.status_code == 401

    anyio.run(run)


def test_public_address_needs_tokens(monkeypatch):
    monkeypatch.setenv("SOLAR_ADVISOR_TOKENS", "")
    monkeypatch.setattr("sys.argv", ["solar-advisor-mcp", "--http", "--host", "0.0.0.0"])  # nosec B104
    with pytest.raises(SystemExit):
        server.main()


def test_hosted_mode_reads_only_uploaded_files(monkeypatch, tmp_path):
    monkeypatch.setenv("SOLAR_ADVISOR_RESTRICT_PATHS", "1")
    monkeypatch.setenv("SOLAR_ADVISOR_DATA_DIR", str(tmp_path / "uploads"))
    store.save_site(SITE)
    with pytest.raises(ValueError, match="upload_csv"):
        server._csv_path("/etc/passwd")
    with pytest.raises(ValueError, match="upload_csv"):
        server._csv_path("../../etc/passwd")
    out = server.upload_csv("h", "Meter Nov", "timestamp,load_kw,pv_kw\n2026-11-01T00:00:00Z,1,0\n")
    assert (out.path, out.rows) == ("h/meter-nov.csv", 1)
    assert server._csv_path(out.path).endswith("uploads/h/meter-nov.csv")
    with pytest.raises(ToolError, match="header"):
        server.upload_csv("h", "x", "1,2,3\n")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_end_to_end_over_http_with_token():
    port = _free_port()
    app = http.build_app("127.0.0.1", ["s3cret"])
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)

    async def run():
        hc = httpx2.AsyncClient(headers={"Authorization": "Bearer s3cret"})
        async with Client(streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=hc)) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert {"daily_plan", "upload_csv", "score_pv_forecasts"} <= names

    try:
        anyio.run(run)
    finally:
        srv.should_exit = True
        th.join(timeout=5)
