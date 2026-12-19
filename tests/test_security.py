"""The dashboard's security posture card and the "Test Rogue Charger Intrusion" demo
button: a real, unauthenticated connection attempt as CP_99 against the real OCPP server
on 127.0.0.1, which must be refused with HTTP 401 before it reaches the controller."""
import asyncio
import dataclasses
import json
import logging
import shutil

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from edge_router import auth, dashboard, server, tls
from edge_router.sim import demo as demo_module
from edge_router.sim.chargers import SimCharger, SimSiteMeter, auth_headers
from edge_router.sim.demo import DemoController

from conftest import OFF_PEAK
from test_dashboard import respond, strict_json

IDS = {"SITE_METER": "Meter-Password-123456", "CP_1": "Charger-One-Password-1"}
needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl command")


@pytest.fixture(scope="module")
def authenticator():
    return auth.Authenticator({i: auth.hash_password(p) for i, p in IDS.items()})


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    if shutil.which("openssl") is None:
        pytest.skip("needs the openssl command")
    return tls.make_dev_certificates(tmp_path_factory.mktemp("tls"))


async def with_site(cfg, test, *, authenticator=None, server_ssl=None, client_ssl=None):
    """A real OCPP server on 127.0.0.1 and a demo controller pointed at it."""
    cs = server.CentralSystem(dataclasses.replace(cfg, call_timeout_s=2.0), clock=lambda: OFF_PEAK)
    ws_server = await server.start_server(cs, "127.0.0.1", 0, authenticator=authenticator,
                                          ssl_context=server_ssl)
    port = ws_server.sockets[0].getsockname()[1]
    host = "localhost" if server_ssl else "127.0.0.1"
    url = f"{'wss' if server_ssl else 'ws'}://{host}:{port}"
    demo = DemoController(cs, SimSiteMeter("SITE_METER", 420.0, quiet=True), ocpp_url=url, client_ssl=client_ssl)
    try:
        return await test(cs, demo, url)
    finally:
        ws_server.close()
        await ws_server.wait_closed()


# --------------------------------------------------------------------------- the intrusion test

def test_rogue_charger_is_blocked_with_401(cfg, authenticator, caplog):
    async def test(cs, demo, url):
        result = await demo.test_rogue_charger()
        return cs, demo, result
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        cs, demo, result = asyncio.run(with_site(cfg, test, authenticator=authenticator))
    assert result["blocked"] is True and result["status"] == 401
    assert result["detail"] == "HTTP 401 Unauthorized" and result["charger_id"] == "CP_99"
    assert result["test_number"] == 1 and demo.last_rogue_test == result
    assert "CP_99" not in cs.chargers                           # never reached the controller
    assert cs.security.refused == 1 and cs.security.accepted == 0
    refusal = cs.security.recent_refusals[-1]
    assert (refusal["charger_id"], refusal["status"], refusal["reason"]) == ("CP_99", 401, "no credentials")
    messages = [r.getMessage() for r in caplog.records]
    assert any(m.startswith("SECURITY: intrusion test") and "blocked (HTTP 401 Unauthorized)" in m
               for m in messages)


def test_every_intrusion_is_counted_even_when_the_log_is_throttled(cfg, authenticator, caplog):
    """The server logs refusals from one address at most once a minute (a flood must not
    bury real alerts), but the security card counts every one."""
    async def test(cs, demo, url):
        for _ in range(3):
            assert (await demo.test_rogue_charger())["blocked"] is True
        return cs, demo
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        cs, demo = asyncio.run(with_site(cfg, test, authenticator=authenticator))
    assert cs.security.refused == 3 and len(cs.security.recent_refusals) == 3
    assert demo.last_rogue_test["test_number"] == 3
    server_lines = [r for r in caplog.records if r.getMessage().startswith("refused a connection")]
    assert len(server_lines) == 1                               # throttled
    assert sum(r.getMessage().startswith("SECURITY:") for r in caplog.records) == 3


def test_real_chargers_keep_working_while_a_rogue_is_refused(cfg, authenticator):
    async def test(cs, demo, url):
        async with connect(f"{url}/CP_1", subprotocols=["ocpp1.6"],
                           additional_headers=auth_headers("CP_1", IDS["CP_1"])):
            await asyncio.sleep(0.05)
            result = await demo.test_rogue_charger()
            assert cs.chargers["CP_1"].online                   # untouched by the attempt
        return cs, result
    cs, result = asyncio.run(with_site(cfg, test, authenticator=authenticator))
    assert result["blocked"] and cs.security.accepted == 1 and cs.security.refused == 1


def test_intrusion_test_reports_when_authentication_is_off(cfg, caplog):
    """Honest result: with authentication off the rogue gets in, and the dashboard says so."""
    async def test(cs, demo, url):
        return await demo.test_rogue_charger()
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        result = asyncio.run(with_site(cfg, test, authenticator=None))
    assert result["blocked"] is False
    assert any(r.levelno == logging.ERROR and "CONNECTED without credentials" in r.getMessage()
               for r in caplog.records)


def test_intrusion_test_when_the_server_is_unreachable(cfg):
    async def test():
        cs = server.CentralSystem(cfg, clock=lambda: OFF_PEAK)
        demo = DemoController(cs, SimSiteMeter("SITE_METER", 420.0, quiet=True), ocpp_url="ws://127.0.0.1:1")
        return await demo.test_rogue_charger()
    result = asyncio.run(test())
    assert result["blocked"] is None and "could not reach" in result["detail"]


def test_rogue_button_endpoint(cfg, authenticator):
    async def test(cs, demo, url):
        app = dashboard.Dashboard(cs, demo=demo)
        reply = app.respond("POST", "/api/demo/rogue-charger", {"content-type": "application/json"}, b"")
        assert asyncio.iscoroutine(reply)                       # the one request that does network I/O
        status, kind, body, _ = await reply
        return cs, status, strict_json(json.loads(body))
    cs, status, body = asyncio.run(with_site(cfg, test, authenticator=authenticator))
    assert status == 200 and body["result"]["blocked"] is True and body["result"]["status"] == 401
    assert body["demo"]["last_rogue_test"]["test_number"] == 1
    assert body["demo"]["rogue_test_running"] is False


def test_rogue_button_over_http(cfg, authenticator):
    """Through the dashboard's real HTTP server, as the browser button does it."""
    async def test(cs, demo, url):
        web = await dashboard.start_dashboard(cs, "127.0.0.1", 0, demo=demo)
        try:
            from test_dashboard import http
            status, _, body = await http(web.port, b"POST /api/demo/rogue-charger HTTP/1.1\r\n"
                                         b"Content-Type: application/json\r\nContent-Length: 0\r\n\r\n")
            state = dashboard.build_state(cs, web.alerts, demo, web.app.page)
            return status, json.loads(body), strict_json(state)
        finally:
            await web.close()
    status, body, state = asyncio.run(with_site(cfg, test, authenticator=authenticator))
    assert status == 200 and body["result"]["blocked"] is True
    assert state["security"]["refused"] == 1
    assert state["security"]["recent_refusals"][0]["charger_id"] == "CP_99"
    assert any(a["message"].startswith("SECURITY: intrusion test") for a in state["alerts"])


def test_rogue_button_refuses_a_second_test_while_one_runs(cfg):
    cs = server.CentralSystem(cfg, clock=lambda: OFF_PEAK)
    demo = DemoController(cs, SimSiteMeter("SITE_METER", 420.0, quiet=True), ocpp_url="ws://127.0.0.1:1")
    demo.rogue_test_running = True
    assert respond(dashboard.Dashboard(cs, demo=demo), "POST", "/api/demo/rogue-charger")[0] == 409


def test_rogue_button_does_not_exist_on_a_live_site(cfg):
    cs = server.CentralSystem(cfg, clock=lambda: OFF_PEAK)
    status, _, body, _ = respond(dashboard.Dashboard(cs), "POST", "/api/demo/rogue-charger")
    assert status == 404 and b"disabled" in body


@needs_openssl
def test_rogue_charger_over_tls_is_still_refused(cfg, authenticator, certs):
    """TLS encrypts, but anyone can complete a TLS handshake: it is the password check
    inside the encrypted connection that stops the rogue charger."""
    async def test(cs, demo, url):
        assert url.startswith("wss://")
        return cs, await demo.test_rogue_charger()
    cs, result = asyncio.run(with_site(cfg, test, authenticator=authenticator,
                                       server_ssl=tls.server_context(certs["cert"], certs["key"]),
                                       client_ssl=tls.client_context(certs["ca"])))
    assert result["blocked"] is True and result["status"] == 401
    assert cs.security.tls_enabled and cs.security.refused == 1


# --------------------------------------------------------------------------- the security card

def test_security_snapshot_without_a_server(cfg):
    cs = server.CentralSystem(cfg, clock=lambda: OFF_PEAK)
    snap = strict_json(cs.security.snapshot())
    assert snap["auth_enabled"] is False and snap["tls_enabled"] is False
    assert (snap["accepted"], snap["refused"], snap["recent_refusals"]) == (0, 0, [])


def test_security_snapshot_reports_auth_and_accepted_logins(cfg, authenticator):
    async def test(cs, demo, url):
        async with connect(f"{url}/CP_1", subprotocols=["ocpp1.6"],
                           additional_headers=auth_headers("CP_1", IDS["CP_1"])):
            await asyncio.sleep(0.05)
        with pytest.raises(InvalidStatus):
            async with connect(f"{url}/CP_1", subprotocols=["ocpp1.6"],
                               additional_headers=auth_headers("CP_1", "Wrong-Password-000000")):
                pass
        return cs
    cs = asyncio.run(with_site(cfg, test, authenticator=authenticator))
    snap = cs.security.snapshot()
    assert snap["auth_enabled"] and snap["credential_count"] == 2
    assert snap["auth_scheme"] == "HTTP Basic, scrypt-hashed passwords"
    assert (snap["accepted"], snap["refused"]) == (1, 1)
    assert snap["recent_refusals"][0]["reason"] == "unknown id or wrong password"
    assert snap["tls_enabled"] is False and snap["tls_versions"] == {}


@needs_openssl
def test_security_snapshot_reports_the_negotiated_tls_version(cfg, authenticator, certs):
    async def test(cs, demo, url):
        client = tls.client_context(certs["ca"])
        cp1 = SimCharger("CP_1", 22.0, quiet=True, password=IDS["CP_1"], ssl_context=client)
        task = asyncio.create_task(cp1.run(url))
        for _ in range(100):
            if cs.security.accepted:
                break
            await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return cs
    cs = asyncio.run(with_site(cfg, test, authenticator=authenticator,
                               server_ssl=tls.server_context(certs["cert"], certs["key"])))
    snap = cs.security.snapshot()
    assert snap["tls_enabled"] and snap["tls_min_version"] == "TLSv1.2"
    assert snap["accepted"] == 1 and set(snap["tls_versions"]) <= {"TLSv1.2", "TLSv1.3"}
    assert sum(snap["tls_versions"].values()) == 1


def test_refusal_bookkeeping_can_never_let_a_rogue_in(authenticator, caplog):
    """If recording a refusal fails, the connection is still refused."""
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    def broken(*args):
        raise RuntimeError("bookkeeping bug")

    class Connection:
        remote_address = ("127.0.0.1", 1)

        def respond(self, status, text):
            return Response(status.value, status.phrase, Headers(), text.encode())

    class Request:
        path = "/CP_99"
        headers = Headers()
    check = server.make_auth_check(authenticator, on_refused=broken)
    with caplog.at_level(logging.ERROR, logger="edge_ocpp_router"):
        response = asyncio.run(check(Connection(), Request()))
    assert response is not None and response.status_code == 401
    assert any("recording a refused connection failed" in r.getMessage() for r in caplog.records)


def test_page_assets_check():
    page = dashboard.page_assets(dashboard.DASHBOARD_HTML.read_bytes())
    assert page == {"embedded_css": True, "external_assets": 0, "offline_ready": True}
    for html in (b'<link rel="stylesheet" href="https://cdn.tailwindcss.com/x.css"> --tw-',
                 b"<script src=//cdn.example/app.js></script> --tw-",
                 b"<style>@import 'x.css'; --tw-</style>",
                 b"<style>body{background:url('https://example.com/a.png')} --tw-</style>"):
        assert dashboard.page_assets(html)["offline_ready"] is False
    assert dashboard.page_assets(b"<style>.a{}</style>") == {"embedded_css": False, "external_assets": 0,
                                                             "offline_ready": False}
    assert dashboard.page_assets(b'<a href="/api/state">x</a> --tw-')["offline_ready"] is True   # same host


def test_state_includes_the_security_card(cfg):
    cs = server.CentralSystem(cfg, clock=lambda: OFF_PEAK)
    app = dashboard.Dashboard(cs)
    state = strict_json(json.loads(respond(app, "GET", "/api/state")[2]))
    assert state["security"]["page"] == {"embedded_css": True, "external_assets": 0, "offline_ready": True}
    assert {"auth_enabled", "tls_enabled", "refused", "accepted", "recent_refusals"} <= set(state["security"])


def test_dashboard_page_has_the_new_controls():
    html = dashboard.DASHBOARD_HTML.read_text()
    for marker in ('id="rogue-btn"', "Test Rogue Charger Intrusion", 'id="mode-segs"', 'id="scenario-segs"',
                   "Security posture", "Local PKI CA", "OCPP Auth", "Air-Gapped CSS", 'id="duck"',
                   "CAISO Offline Cache", "/api/demo/rogue-charger", "/api/demo/price-scenario",
                   "/api/demo/pricing-mode"):
        assert marker in html


# --------------------------------------------------------------------------- demo --tls

def test_demo_tls_needs_the_dev_certificates(tmp_path):
    with pytest.raises(tls.TLSError, match="dev-certs"):
        demo_module.demo_tls(tmp_path)


@needs_openssl
def test_demo_tls_uses_the_dev_certificates(certs):
    server_ssl, client_ssl = demo_module.demo_tls(certs["cert"].parent)
    assert server_ssl is not None and client_ssl.verify_mode.name == "CERT_REQUIRED"


# --------------------------------------------------------------------------- outside chargers (EVerest)

def test_demo_lets_in_an_outside_charger_with_its_own_password_only(cfg, tmp_path):
    """demo --credentials: an outside charger (EVerest in Docker) connects with the
    password in the file; without it, or with a wrong one, it is still refused."""
    path = tmp_path / "credentials.json"
    password = "Everest-Password-12345"
    auth.save_credentials(path, {"EVEREST_1": auth.hash_password(password)})
    outside = demo_module.outside_charger_hashes(path, ["SITE_METER", "CP_1"])
    hashes = {i: auth.hash_password(p) for i, p in IDS.items()} | outside

    async def attempt(url, charger_id, password):
        try:
            async with connect(f"{url}/{charger_id}", subprotocols=["ocpp1.6"],
                               additional_headers=auth_headers(charger_id, password), open_timeout=5):
                return "connected"
        except InvalidStatus as error:
            return error.response.status_code

    async def test(cs, demo, url):
        return [await attempt(url, "EVEREST_1", password),
                await attempt(url, "EVEREST_1", None),
                await attempt(url, "EVEREST_1", "Wrong-Password-1234567"),
                await attempt(url, "CP_1", IDS["CP_1"])]
    results = asyncio.run(with_site(cfg, test, authenticator=auth.Authenticator(hashes)))
    assert results == ["connected", 401, 401, "connected"]


def test_outside_charger_may_not_reuse_a_demo_id(tmp_path):
    path = tmp_path / "credentials.json"
    auth.save_credentials(path, {"CP_1": auth.hash_password("Some-Password-1234567")})
    with pytest.raises(auth.CredentialsError, match="CP_1 is one of the demo's own"):
        demo_module.outside_charger_hashes(path, ["SITE_METER", "CP_1"])


def test_outside_credentials_file_must_exist(tmp_path):
    with pytest.raises(auth.CredentialsError, match="not found"):
        demo_module.outside_charger_hashes(tmp_path / "missing.json", ["CP_1"])
