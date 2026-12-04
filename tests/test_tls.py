"""TLS (OCPP 1.6 Security Profile 2, with the passwords from auth.py): certificates,
the server and dashboard over wss:// and https://, and what is refused. Real
connections on 127.0.0.1 only. Needs the openssl command to make test certificates."""
import asyncio
import dataclasses
import json
import logging
import shutil
import ssl
import stat

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus
from websockets.headers import build_authorization_basic

from edge_router import auth, dashboard, server, tls
from edge_router.sim.chargers import SimCharger, SimSiteMeter

from conftest import OFF_PEAK

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl command")

IDS = {"SITE_METER": "Meter-Password-123456", "CP_1": "Charger-One-Password-1"}


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    return tls.make_dev_certificates(tmp_path_factory.mktemp("tls"))


@pytest.fixture(scope="module")
def other_certs(tmp_path_factory):
    """A second, unrelated CA and certificate, issued for a different name."""
    return tls.make_dev_certificates(tmp_path_factory.mktemp("other"), hosts=("other.example",))


@pytest.fixture(scope="module")
def authenticator():
    return auth.Authenticator({i: auth.hash_password(p) for i, p in IDS.items()})


def strict_client(ca):
    """What Python 3.13+ does by default: strict X.509 checks."""
    context = tls.client_context(ca)
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    return context


# --------------------------------------------------------------------------- certificates

def test_dev_certificates(certs):
    for path in certs.values():
        assert path.is_file()
    key_dir = certs["key"].parent
    assert stat.S_IMODE(certs["key"].stat().st_mode) == 0o600
    assert stat.S_IMODE((key_dir / "ca.key").stat().st_mode) == 0o600
    assert sorted(p.name for p in key_dir.iterdir()) == ["ca.key", "ca.pem", "server.key", "server.pem"]
    tls.server_context(certs["cert"], certs["key"])             # cert and key belong together


def test_dev_certificates_refuse_to_overwrite(certs):
    with pytest.raises(tls.TLSError, match="already exists"):
        tls.make_dev_certificates(certs["key"].parent)


def test_dev_certificates_force_replaces(tmp_path):
    first = tls.make_dev_certificates(tmp_path)
    before = first["cert"].read_bytes()
    tls.make_dev_certificates(tmp_path, force=True)
    assert first["cert"].read_bytes() != before


@pytest.mark.parametrize("hosts", [(), ("",), ("bad name",), ("a,b",), ("x=y",)])
def test_dev_certificates_bad_hosts(tmp_path, hosts):
    with pytest.raises(tls.TLSError):
        tls.make_dev_certificates(tmp_path, hosts=hosts)


def test_dev_certs_cli(tmp_path, capsys):
    assert tls.cli(["dev-certs", "--out", str(tmp_path), "--host", "gw.site.local", "--host", "10.0.0.5"]) == 0
    assert "server.pem" in capsys.readouterr().out
    assert tls.cli(["dev-certs", "--out", str(tmp_path)]) == 1             # won't overwrite
    assert "already exists" in capsys.readouterr().err


def test_server_context_is_tls12_or_newer(certs):
    assert tls.server_context(certs["cert"], certs["key"]).minimum_version == ssl.TLSVersion.TLSv1_2
    assert tls.client_context(certs["ca"]).minimum_version == ssl.TLSVersion.TLSv1_2


def test_server_context_errors(certs, other_certs, tmp_path):
    with pytest.raises(tls.TLSError, match="not found"):
        tls.server_context(tmp_path / "nope.pem", certs["key"])
    with pytest.raises(tls.TLSError, match="not found"):
        tls.server_context(certs["cert"], tmp_path / "nope.key")
    with pytest.raises(tls.TLSError, match="cannot use"):
        tls.server_context(certs["cert"], other_certs["key"])              # key of another cert
    junk = tmp_path / "junk.pem"
    junk.write_text("not a certificate")
    with pytest.raises(tls.TLSError):
        tls.server_context(junk, certs["key"])


def test_client_context_errors(tmp_path):
    with pytest.raises(tls.TLSError, match="not found"):
        tls.client_context(tmp_path / "nope.pem")
    junk = tmp_path / "junk.pem"
    junk.write_text("not a certificate")
    with pytest.raises(tls.TLSError):
        tls.client_context(junk)


def test_key_file_too_open(certs, tmp_path):
    assert not tls.key_file_too_open(certs["key"])
    loose = tmp_path / "loose.key"
    loose.write_bytes(certs["key"].read_bytes())
    loose.chmod(0o644)
    assert tls.key_file_too_open(loose)


# --------------------------------------------------------------------------- OCPP over wss://

async def with_tls_server(cfg, certs, authenticator, test, **changes):
    cs = server.CentralSystem(dataclasses.replace(cfg, call_timeout_s=2.0, **changes), clock=lambda: OFF_PEAK)
    ws_server = await server.start_server(cs, "127.0.0.1", 0, authenticator=authenticator,
                                          ssl_context=tls.server_context(certs["cert"], certs["key"]))
    port = ws_server.sockets[0].getsockname()[1]
    try:
        return await test(cs, port)
    finally:
        ws_server.close()
        await ws_server.wait_closed()


async def boot(url, charger_id, password, ssl_context):
    headers = {"Authorization": build_authorization_basic(charger_id, password)}
    async with connect(f"{url}/{charger_id}", subprotocols=["ocpp1.6"], ssl=ssl_context,
                       additional_headers=headers, open_timeout=5) as ws:
        await ws.send(json.dumps([2, "1", "BootNotification", {"chargePointVendor": "T", "chargePointModel": "T"}]))
        while True:
            message = json.loads(await ws.recv())
            if message[0] == 3 and message[1] == "1":
                return message[2]


def test_charger_connects_over_tls(cfg, certs, authenticator):
    async def test(cs, port):
        reply = await boot(f"wss://127.0.0.1:{port}", "CP_1", IDS["CP_1"], strict_client(certs["ca"]))
        assert reply["status"] == "Accepted"
        reply = await boot(f"wss://localhost:{port}", "CP_1", IDS["CP_1"], strict_client(certs["ca"]))
        assert reply["status"] == "Accepted"                    # the name is in the certificate too
        return cs
    cs = asyncio.run(with_tls_server(cfg, certs, authenticator, test))
    assert "CP_1" in cs.chargers


def test_wrong_password_still_refused_over_tls(cfg, certs, authenticator):
    async def test(cs, port):
        with pytest.raises(InvalidStatus) as refused:
            await boot(f"wss://127.0.0.1:{port}", "CP_1", "Wrong-Password-000000", tls.client_context(certs["ca"]))
        assert refused.value.response.status_code == 401
        return cs
    assert asyncio.run(with_tls_server(cfg, certs, authenticator, test)).chargers == {}


def test_untrusted_server_certificate_is_rejected(cfg, certs, other_certs, authenticator):
    """A charger that trusts a different CA refuses the server: nobody can pose as it."""
    async def test(cs, port):
        with pytest.raises(ssl.SSLCertVerificationError):
            await boot(f"wss://127.0.0.1:{port}", "CP_1", IDS["CP_1"], tls.client_context(other_certs["ca"]))
        return cs
    assert asyncio.run(with_tls_server(cfg, certs, authenticator, test)).chargers == {}


def test_certificate_for_another_name_is_rejected(cfg, other_certs, authenticator):
    """A valid certificate for other.example is no good for 127.0.0.1."""
    async def test(cs, port):
        with pytest.raises(ssl.SSLCertVerificationError):
            await boot(f"wss://127.0.0.1:{port}", "CP_1", IDS["CP_1"], tls.client_context(other_certs["ca"]))
        return cs
    asyncio.run(with_tls_server(cfg, other_certs, authenticator, test))


def test_plain_ws_client_is_refused(cfg, certs, authenticator, caplog):
    """A plain-text client never gets as far as the password check."""
    async def test(cs, port):
        headers = {"Authorization": build_authorization_basic("CP_1", IDS["CP_1"])}
        with pytest.raises(Exception):
            async with connect(f"ws://127.0.0.1:{port}/CP_1", subprotocols=["ocpp1.6"],
                               additional_headers=headers, open_timeout=3):
                pass
        return cs
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        cs = asyncio.run(with_tls_server(cfg, certs, authenticator, test))
    assert cs.chargers == {}
    assert not any("refused a connection" in r.message for r in caplog.records)


def tls11_client(ca):
    """A client that really can speak TLS 1.1 (OpenSSL 3 only allows it at security level 0)."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(ca)
    context.set_ciphers("DEFAULT:@SECLEVEL=0")
    context.minimum_version = ssl.TLSVersion.TLSv1
    context.maximum_version = ssl.TLSVersion.TLSv1_1
    return context


async def tls_handshake(server_context, client_context):
    """True if a TLS handshake between the two contexts succeeds."""
    srv = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", 0, ssl=server_context)
    port = srv.sockets[0].getsockname()[1]
    try:
        _, writer = await asyncio.open_connection("127.0.0.1", port, ssl=client_context,
                                                  server_hostname="localhost")
        writer.close()
        return True
    except (ssl.SSLError, OSError):
        return False
    finally:
        srv.close()
        await srv.wait_closed()


@pytest.mark.filterwarnings("ignore:ssl.TLSVersion.TLSv1:DeprecationWarning")
def test_tls_11_client_is_refused(certs):
    permissive = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    permissive.set_ciphers("DEFAULT:@SECLEVEL=0")
    permissive.minimum_version = ssl.TLSVersion.TLSv1
    permissive.load_cert_chain(certs["cert"], certs["key"])
    # Control: the old client does speak TLS 1.1, so a refusal below comes from our server.
    assert asyncio.run(tls_handshake(permissive, tls11_client(certs["ca"])))
    assert not asyncio.run(tls_handshake(tls.server_context(certs["cert"], certs["key"]), tls11_client(certs["ca"])))
    assert asyncio.run(tls_handshake(tls.server_context(certs["cert"], certs["key"]), tls.client_context(certs["ca"])))


def test_simulated_site_runs_over_tls(cfg, certs, authenticator):
    async def test(cs, port):
        url = f"wss://localhost:{port}"
        client = tls.client_context(certs["ca"])
        cp1 = SimCharger("CP_1", 22.0, quiet=True, password=IDS["CP_1"], ssl_context=client)
        cp1.meter_interval_s = 0.1
        meter = SimSiteMeter("SITE_METER", 470.0, chargers=[cp1], interval_s=0.2, quiet=True,
                             password=IDS["SITE_METER"], ssl_context=client)
        tasks = [asyncio.create_task(server.allocation_loop(cs)), asyncio.create_task(meter.run(url)),
                 asyncio.create_task(cp1.run(url))]
        try:
            await asyncio.sleep(2.0)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return cs, cp1
    cs, cp1 = asyncio.run(with_tls_server(cfg, certs, authenticator, test, allocation_interval_s=0.1,
                                          meter_sample_interval_s=1))
    assert cs.site_load_kw is not None
    assert cp1.received and cp1.received[-1][1] > 0


# --------------------------------------------------------------------------- dashboard over https://

async def https_get(port, path, ssl_context):
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=ssl_context,
                                                   server_hostname="localhost")
    writer.write(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
    await writer.drain()
    data = await reader.read()
    writer.close()
    return data


def test_dashboard_over_https(cfg, certs):
    async def test():
        cs = server.CentralSystem(cfg, clock=lambda: OFF_PEAK)
        web = await dashboard.start_dashboard(cs, "127.0.0.1", 0,
                                              ssl_context=tls.server_context(certs["cert"], certs["key"]))
        try:
            page = await https_get(web.port, "/", strict_client(certs["ca"]))
            state = await https_get(web.port, "/api/state", tls.client_context(certs["ca"]))
            with pytest.raises((ssl.SSLError, ConnectionError, asyncio.IncompleteReadError)):
                reader, writer = await asyncio.open_connection("127.0.0.1", web.port)
                writer.write(b"GET / HTTP/1.1\r\n\r\n")             # plain http to the https port
                await writer.drain()
                reply = await asyncio.wait_for(reader.read(), 5)
                writer.close()
                if not reply.startswith(b"HTTP/1.1 200"):
                    raise ConnectionError("refused")
        finally:
            await web.close()
        return page, state
    page, state = asyncio.run(test())
    assert page.startswith(b"HTTP/1.1 200") and b"<html" in page
    assert state.startswith(b"HTTP/1.1 200") and b'"site"' in state


# --------------------------------------------------------------------------- startup

def test_load_tls_off_on_loopback(cfg):
    assert server.load_tls(cfg) is None                         # shipped test config: localhost, no TLS


def test_load_tls_on(cfg, certs, caplog):
    with caplog.at_level(logging.INFO, logger="edge_ocpp_router"):
        context = server.load_tls(dataclasses.replace(cfg, tls_cert_path=str(certs["cert"]),
                                                      tls_key_path=str(certs["key"])))
    assert isinstance(context, ssl.SSLContext)
    assert any("TLS on" in r.message for r in caplog.records)
    assert not any("can be read by other users" in r.message for r in caplog.records)


def test_load_tls_warns_about_readable_key(cfg, certs, tmp_path, caplog):
    loose = tmp_path / "server.key"
    loose.write_bytes(certs["key"].read_bytes())
    loose.chmod(0o644)
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        server.load_tls(dataclasses.replace(cfg, tls_cert_path=str(certs["cert"]), tls_key_path=str(loose)))
    assert any("can be read by other users" in r.message for r in caplog.records)


def test_load_tls_missing_file(cfg, certs, tmp_path):
    with pytest.raises(tls.TLSError, match="not found"):
        server.load_tls(dataclasses.replace(cfg, tls_cert_path=str(tmp_path / "nope.pem"),
                                            tls_key_path=str(certs["key"])))
