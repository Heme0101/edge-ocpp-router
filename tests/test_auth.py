"""Charger and site-meter authentication (OCPP 1.6 Security Profile 1): password hashing,
the credentials file, the management command, and the server's handshake check over
real websockets on 127.0.0.1."""
import asyncio
import dataclasses
import json
import logging
import stat

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus
from websockets.headers import build_authorization_basic

from edge_router import auth, server
from edge_router.sim.chargers import SimCharger, SimSiteMeter

from conftest import OFF_PEAK

PASSWORD = "Correct-Horse-Battery-9"        # 23 characters
OTHER = "Wrong-Password-000000"


# --------------------------------------------------------------------------- hashing

def test_hash_and_verify_round_trip():
    encoded = auth.hash_password(PASSWORD)
    assert encoded.startswith("scrypt$16384$8$1$")
    assert PASSWORD not in encoded
    assert auth.verify_password(PASSWORD, encoded)
    assert not auth.verify_password(OTHER, encoded)
    assert not auth.verify_password(PASSWORD[:-1], encoded)


def test_same_password_hashes_differently():
    """A random salt per hash: equal passwords are not visible as equal hashes."""
    assert auth.hash_password(PASSWORD) != auth.hash_password(PASSWORD)


@pytest.mark.parametrize("encoded", [
    "", "scrypt", "bcrypt$16384$8$1$AAAAAAAAAAA=$AAAAAAAAAAAAAAAAAAAAAA==",
    "scrypt$1000$8$1$AAAAAAAAAAA=$AAAAAAAAAAAAAAAAAAAAAA==",        # n not a power of 2
    "scrypt$16384$8$1$not base64$AAAAAAAAAAAAAAAAAAAAAA==",
    "scrypt$16384$8$1$AAAA$AAAAAAAAAAAAAAAAAAAAAA==",               # salt too short
    "scrypt$1048576$64$1$AAAAAAAAAAA=$AAAAAAAAAAAAAAAAAAAAAA==",    # would need gigabytes
    None, 5,
])
def test_malformed_hash_never_verifies(encoded):
    assert not auth.verify_password(PASSWORD, encoded)


def test_non_string_password_never_verifies():
    assert not auth.verify_password(None, auth.hash_password(PASSWORD))


@pytest.mark.parametrize("password", ["short", "x" * 15, "x" * 41, "has a space 12345", "tab\there-12345678",
                                      "non-ascii-é-12345678", None])
def test_bad_passwords_rejected(password):
    with pytest.raises(auth.CredentialsError):
        auth.hash_password(password)


def test_generated_passwords():
    passwords = {auth.generate_password() for _ in range(50)}
    assert len(passwords) == 50
    for password in passwords:
        assert len(password) == 32 and password.isalnum() and password.isascii()
        auth.check_password(password)


@pytest.mark.parametrize("charger_id", ["", " CP_1", "CP_1 ", "CP:1", "a/b", "CP\n1", "x" * 256, None])
def test_bad_charger_ids_rejected(charger_id):
    with pytest.raises(auth.CredentialsError):
        auth.check_charger_id(charger_id)


# --------------------------------------------------------------------------- credentials file

def test_save_and_load(tmp_path):
    path = tmp_path / "credentials.json"
    hashes = {"CP_1": auth.hash_password(PASSWORD), "SITE_METER": auth.hash_password(OTHER)}
    auth.save_credentials(path, hashes)
    assert auth.load_credentials(path) == hashes
    assert stat.S_IMODE(path.stat().st_mode) == 0o600          # owner only
    assert PASSWORD not in path.read_text() and OTHER not in path.read_text()
    assert list(tmp_path.iterdir()) == [path]                   # no temporary file left behind


def test_missing_file(tmp_path):
    with pytest.raises(auth.CredentialsError, match="not found"):
        auth.load_credentials(tmp_path / "nope.json")


@pytest.mark.parametrize("content", [
    "{ not json",
    "[]",
    json.dumps({"chargers": {}}),
    json.dumps({"version": 2, "chargers": {}}),
    json.dumps({"version": True, "chargers": {}}),
    json.dumps({"version": 1, "chargers": []}),
    json.dumps({"version": 1, "chargers": {}, "extra": 1}),
    json.dumps({"version": 1, "chargers": {"CP_1": "plain-text-password"}}),
    json.dumps({"version": 1, "chargers": {"CP:1": "scrypt$16384$8$1$AAAAAAAAAAA=$AAAAAAAAAAAAAAAAAAAAAA=="}}),
])
def test_damaged_file_is_refused(tmp_path, content):
    """A damaged file stops the server at startup instead of silently locking chargers out."""
    path = tmp_path / "credentials.json"
    path.write_text(content)
    with pytest.raises(auth.CredentialsError):
        auth.load_credentials(path)


def test_authenticator():
    authenticator = auth.Authenticator({"CP_1": auth.hash_password(PASSWORD)})
    assert "CP_1" in authenticator and "CP_2" not in authenticator and len(authenticator) == 1
    assert authenticator.check("CP_1", PASSWORD)
    assert not authenticator.check("CP_1", OTHER)
    assert not authenticator.check("CP_2", PASSWORD)            # unknown id
    assert not authenticator.check("CP_2", "")
    assert asyncio.run(authenticator.check_async("CP_1", PASSWORD))


def test_authenticator_rejects_malformed_hash():
    with pytest.raises(auth.CredentialsError):
        auth.Authenticator({"CP_1": "plain-text-password"})


# --------------------------------------------------------------------------- command line

def cli(tmp_path, *args):
    return auth.cli(["--credentials", str(tmp_path / "credentials.json"), *args])


def test_cli_add_list_remove(tmp_path, capsys):
    plain = tmp_path / "sim_passwords.json"
    assert cli(tmp_path, "add", "SITE_METER", "CP_1", "--password-file", str(plain)) == 0
    out = capsys.readouterr().out
    passwords = json.loads(plain.read_text())
    assert set(passwords) == {"SITE_METER", "CP_1"}
    assert passwords["CP_1"] in out                              # shown once, to set in the charger
    assert stat.S_IMODE(plain.stat().st_mode) == 0o600
    authenticator = auth.Authenticator.from_file(tmp_path / "credentials.json")
    assert authenticator.check("CP_1", passwords["CP_1"])
    assert authenticator.check("SITE_METER", passwords["SITE_METER"])

    assert cli(tmp_path, "list") == 0
    assert capsys.readouterr().out.split() == ["CP_1", "SITE_METER"]
    assert cli(tmp_path, "remove", "CP_1") == 0
    assert set(auth.load_credentials(tmp_path / "credentials.json")) == {"SITE_METER"}


def test_cli_add_existing_needs_replace(tmp_path, capsys):
    plain = tmp_path / "p.json"
    cli(tmp_path, "add", "CP_1", "--password-file", str(plain))
    first = json.loads(plain.read_text())["CP_1"]
    assert cli(tmp_path, "add", "CP_1") == 1
    assert "--replace" in capsys.readouterr().err
    assert auth.Authenticator.from_file(tmp_path / "credentials.json").check("CP_1", first)   # unchanged
    assert cli(tmp_path, "add", "CP_1", "--replace", "--password-file", str(plain)) == 0
    second = json.loads(plain.read_text())["CP_1"]
    authenticator = auth.Authenticator.from_file(tmp_path / "credentials.json")
    assert second != first and authenticator.check("CP_1", second) and not authenticator.check("CP_1", first)


def test_cli_prompt(tmp_path, monkeypatch):
    answers = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr(auth.getpass, "getpass", lambda prompt="": next(answers))
    assert cli(tmp_path, "add", "CP_9", "--prompt") == 0
    assert auth.Authenticator.from_file(tmp_path / "credentials.json").check("CP_9", PASSWORD)


def test_cli_prompt_mismatch(tmp_path, monkeypatch):
    answers = iter([PASSWORD, OTHER])
    monkeypatch.setattr(auth.getpass, "getpass", lambda prompt="": next(answers))
    assert cli(tmp_path, "add", "CP_9", "--prompt") == 1
    assert not (tmp_path / "credentials.json").exists()


@pytest.mark.parametrize("args", [["add", "CP:1"], ["add", "CP_1", "CP_1"], ["remove", "CP_404"],
                                  ["add", "CP_1", "CP_2", "--prompt"]])
def test_cli_errors(tmp_path, args):
    auth.save_credentials(tmp_path / "credentials.json", {})
    assert cli(tmp_path, *args) == 1


# --------------------------------------------------------------------------- the server's check

IDS = {"SITE_METER": "Meter-Password-123456", "CP_1": "Charger-One-Password-1", "CP_2": "Charger-Two-Password-2"}


@pytest.fixture(scope="module")
def authenticator():
    return auth.Authenticator({i: auth.hash_password(p) for i, p in IDS.items()})


async def with_auth_server(cfg, authenticator, test, **changes):
    cs = server.CentralSystem(dataclasses.replace(cfg, call_timeout_s=2.0, **changes), clock=lambda: OFF_PEAK)
    ws_server = await server.start_server(cs, "127.0.0.1", 0, authenticator=authenticator)
    url = f"ws://127.0.0.1:{ws_server.sockets[0].getsockname()[1]}"
    try:
        return await test(cs, url)
    finally:
        ws_server.close()
        await ws_server.wait_closed()


async def boot(url, charger_id, header=None):
    """Connect, send a BootNotification and return the reply payload."""
    headers = None if header is None else {"Authorization": header}
    async with connect(f"{url}/{charger_id}", subprotocols=["ocpp1.6"], additional_headers=headers) as ws:
        await ws.send(json.dumps([2, "1", "BootNotification",
                                  {"chargePointVendor": "Test", "chargePointModel": "T1"}]))
        while True:
            message = json.loads(await ws.recv())
            if message[0] == 3 and message[1] == "1":
                return message[2]


def basic(user, password):
    return build_authorization_basic(user, password)


def test_valid_credentials_connect(cfg, authenticator):
    async def test(cs, url):
        reply = await boot(url, "CP_1", basic("CP_1", IDS["CP_1"]))
        assert reply["status"] == "Accepted"
        return cs
    cs = asyncio.run(with_auth_server(cfg, authenticator, test))
    assert "CP_1" in cs.chargers


@pytest.mark.parametrize("charger_id, header", [
    ("CP_1", None),                                             # no credentials
    ("CP_1", basic("CP_1", "Wrong-Password-000000")),           # wrong password
    ("CP_9", basic("CP_9", IDS["CP_1"])),                       # unknown id
    ("CP_2", basic("CP_1", IDS["CP_1"])),                       # CP_1's login used as CP_2
    ("SITE_METER", basic("CP_1", IDS["CP_1"])),                 # a charger posing as the meter
    ("SITE_METER", basic("SITE_METER", IDS["CP_1"])),           # the meter's id, wrong password
    ("CP_1", "Bearer abc"),                                     # unsupported scheme
    ("CP_1", "Basic !!!not-base64"),                            # malformed
    ("", basic("", "x" * 20)),                                  # no id in the URL
])
def test_bad_credentials_are_refused(cfg, authenticator, charger_id, header, caplog):
    async def test(cs, url):
        with pytest.raises(InvalidStatus) as refused:
            await boot(url, charger_id, header)
        assert refused.value.response.status_code == 401
        assert refused.value.response.headers["WWW-Authenticate"] == 'Basic realm="edge-ocpp-router", charset="UTF-8"'
        return cs
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        cs = asyncio.run(with_auth_server(cfg, authenticator, test))
    assert cs.chargers == {}                                    # the controller never saw it
    assert any("refused a connection" in r.message for r in caplog.records)
    assert all(IDS["CP_1"] not in r.getMessage() for r in caplog.records)   # passwords never logged


def test_failed_login_cannot_displace_a_connected_charger(cfg, authenticator):
    """The hijack this prevents: connecting with a real charger's id used to replace its
    connection. Now the impostor is refused during the handshake and the charger stays."""
    async def test(cs, url):
        headers = {"Authorization": basic("CP_1", IDS["CP_1"])}
        async with connect(f"{url}/CP_1", subprotocols=["ocpp1.6"], additional_headers=headers) as real:
            with pytest.raises(InvalidStatus):
                await boot(url, "CP_1", basic("CP_1", "Wrong-Password-000000"))
            await real.send(json.dumps([2, "7", "Heartbeat", {}]))
            reply = json.loads(await real.recv())
            assert reply[0] == 3 and reply[1] == "7"            # still connected and answered
    asyncio.run(with_auth_server(cfg, authenticator, test))


def test_rejection_logging_is_rate_limited(cfg, authenticator, caplog):
    """A flood of bad logins must not bury real alerts on the dashboard."""
    async def test(cs, url):
        for _ in range(5):
            with pytest.raises(InvalidStatus):
                await boot(url, "CP_1", basic("CP_1", "Wrong-Password-000000"))
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        asyncio.run(with_auth_server(cfg, authenticator, test))
    assert sum("refused a connection" in r.message for r in caplog.records) == 1


def test_rate_limit_reports_suppressed_count():
    times = iter([0.0, 1.0, 2.0, 61.0])
    check = server.make_auth_check(auth.Authenticator({}), clock=lambda: next(times))

    class Connection:
        remote_address = ("192.0.2.1", 5000)

        def respond(self, status, text):
            class Response:
                headers = {}
            return Response()

    class Request:
        path = "/CP_1"
        headers = {}

    records = []
    handler = logging.Handler()
    handler.emit = records.append
    server.log.addHandler(handler)
    try:
        for _ in range(4):
            asyncio.run(check(Connection(), Request()))
    finally:
        server.log.removeHandler(handler)
    messages = [r.getMessage() for r in records]
    assert len(messages) == 2 and "+2 more from this address" in messages[1]


def test_simulated_site_runs_with_authentication(cfg, authenticator):
    """The simulators log in with their passwords and the site runs normally."""
    async def test(cs, url):
        cp1 = SimCharger("CP_1", 22.0, quiet=True, password=IDS["CP_1"])
        cp1.meter_interval_s = 0.1
        meter = SimSiteMeter("SITE_METER", 470.0, chargers=[cp1], interval_s=0.2, quiet=True,
                             password=IDS["SITE_METER"])
        tasks = [asyncio.create_task(server.allocation_loop(cs)), asyncio.create_task(meter.run(url)),
                 asyncio.create_task(cp1.run(url))]
        try:
            await asyncio.sleep(2.0)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return cs, cp1
    cs, cp1 = asyncio.run(with_auth_server(cfg, authenticator, test, allocation_interval_s=0.1,
                                           meter_sample_interval_s=1))
    assert cs.site_load_kw is not None                          # the meter's readings were accepted
    assert cp1.received and cp1.received[-1][1] > 0             # the charger got a real limit


def test_simulated_meter_with_wrong_password_is_ignored(cfg, authenticator):
    """A fake meter can't feed the controller readings: the budget stays at the safe floor."""
    async def test(cs, url):
        meter = SimSiteMeter("SITE_METER", 0.0, interval_s=0.2, quiet=True, password="Not-The-Password-123")
        task = asyncio.create_task(meter.run(url))
        await asyncio.sleep(1.0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return cs
    cs = asyncio.run(with_auth_server(cfg, authenticator, test))
    assert cs.site_load_kw is None and "SITE_METER" not in cs.chargers


# --------------------------------------------------------------------------- startup

def test_load_authenticator_from_config(cfg, tmp_path, caplog):
    path = tmp_path / "credentials.json"
    auth.save_credentials(path, {"CP_1": auth.hash_password(PASSWORD)})
    with caplog.at_level(logging.INFO, logger="edge_ocpp_router"):
        authenticator = server.load_authenticator(dataclasses.replace(cfg, credentials_path=str(path)))
    assert authenticator.check("CP_1", PASSWORD)
    assert any("SITE_METER has no credentials" in r.message for r in caplog.records)


def test_load_authenticator_off_warns(cfg, caplog):
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        assert server.load_authenticator(dataclasses.replace(cfg, credentials_path=None)) is None
    assert any("authentication is OFF" in r.message for r in caplog.records)


def test_load_authenticator_missing_file(cfg, tmp_path):
    with pytest.raises(auth.CredentialsError, match="not found"):
        server.load_authenticator(dataclasses.replace(cfg, credentials_path=str(tmp_path / "nope.json")))
