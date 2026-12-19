"""The Shelly Pro 3EM CT meter over Modbus TCP: register decoding, the Modbus TCP client
(against the simulated meter and against deliberately broken servers), address
allowlisting, the NEC 625.42 safe-throttle fallback when readings stop, and the
dashboard's "CT Meter Telemetry (Modbus TCP)" card. All offline: every server is on
127.0.0.1."""
import asyncio
import dataclasses
import ipaddress
import json
import logging
import math
import struct
import time

import pytest

from edge_router import dashboard, gateway, server
from edge_router import shelly_modbus as sm
from edge_router.config import DEFAULT_CONFIG_PATH, DEMO_CONFIG_PATH, ConfigError, is_allowed_meter_ip, load_site_config
from edge_router.sim.chargers import SimSiteMeter
from edge_router.sim.demo import DemoController
from edge_router.sim.sim_shelly_modbus import DOCUMENTED, SimShellyPro3EM, phase_voltage_v

from conftest import OFF_PEAK
from test_dashboard import respond, strict_json
from test_server import Clock, make, run, site_load


@pytest.fixture
def scfg(cfg):
    """The test site, with its CT reading from a Shelly Pro 3EM on Modbus TCP. Scale factor
    1, so a reading is the building load as given (tests of the scaling set it)."""
    return dataclasses.replace(cfg, ct_source="shelly_modbus", shelly_ip="127.0.0.1", shelly_port=None,
                               shelly_unit_id=1, ct_poll_interval_s=0.5, ct_timeout_s=1.0,
                               ct_meter_stale_after_s=2.0, ct_scale_factor=1.0)


@pytest.fixture
def fast(scfg):
    """Short intervals for tests against a real socket."""
    return dataclasses.replace(scfg, ct_poll_interval_s=0.1, ct_timeout_s=0.3, ct_meter_stale_after_s=0.6)


def reading(total_kw, *, voltage=120.0, pf=0.95, warnings=()):
    per_phase_w = total_kw * 1000.0 / 3
    phase = sm.PhaseReading(voltage, abs(per_phase_w) / pf / voltage, per_phase_w, abs(per_phase_w) / pf, pf)
    return sm.ShellyReading(1_765_000_000, 3 * phase.current_a, total_kw * 1000.0, 3 * phase.apparent_va,
                            (phase, phase, phase), tuple(warnings))


def sim_blocks(sim):
    """The registers one poll reads from `sim`: (head block, [phase blocks])."""
    base = sim.base
    return (sim.registers(base + sm.HEAD_BLOCK[0], sm.HEAD_BLOCK[1]),
            [sim.registers(base + offset, count) for offset, count in sm.PHASE_BLOCKS])


async def until(condition, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------- register decoding

def test_float_words_in_both_orders():
    # 120.0 V is 0x42F00000 as an IEEE-754 float32.
    assert sm.registers_to_float(0x42F0, 0x0000, low_word_first=False) == 120.0
    assert sm.registers_to_float(0x0000, 0x42F0, low_word_first=True) == 120.0
    assert sm.float_to_registers(120.0, low_word_first=True) == (0x0000, 0x42F0)
    assert sm.float_to_registers(120.0, low_word_first=False) == (0x42F0, 0x0000)
    assert sm.registers_to_float(0xC2C8, 0x0000, low_word_first=False) == -100.0     # export


@pytest.mark.parametrize("value", [0.0, 1.5, -2.25, 230.1, 123456.789, -98765.4321, 1e-3])
@pytest.mark.parametrize("low_word_first", [True, False])
def test_float_round_trip(value, low_word_first):
    words = sm.float_to_registers(value, low_word_first=low_word_first)
    assert all(0 <= w <= 0xFFFF for w in words)
    decoded = sm.registers_to_float(*words, low_word_first=low_word_first)
    assert decoded == struct.unpack(">f", struct.pack(">f", value))[0]       # float32 precision


@pytest.mark.parametrize("low_word_first", [True, False])
def test_uint32_round_trip(low_word_first):
    for value in (0, 1, 0xFFFF, 0x10000, 1_765_000_000, 0xFFFFFFFF):
        words = sm.uint32_to_registers(value, low_word_first=low_word_first)
        assert sm.registers_to_uint32(*words, low_word_first=low_word_first) == value
    assert sm.registers_to_uint32(0x0001, 0x0002, low_word_first=False) == 0x00010002
    assert sm.registers_to_uint32(0x0001, 0x0002, low_word_first=True) == 0x00020001


def test_decode_a_simulated_meter():
    sim = SimShellyPro3EM(lambda: 90.0, phase_voltage_v=120.0, power_factor=0.95, voltage_noise_v=0.0,
                          wall_clock=lambda: 1_765_000_000.0)
    head, phases = sim_blocks(sim)
    r = sm.decode_reading(head, phases, low_word_first=True)
    assert r.total_power_w == pytest.approx(90_000.0, rel=1e-6)
    assert r.timestamp == 1_765_000_000 and r.warnings == ()
    assert [p.voltage_v for p in r.phases] == [pytest.approx(120.0)] * 3
    assert sum(p.power_w for p in r.phases) == pytest.approx(r.total_power_w, rel=1e-6)
    for share, p in zip(sim.phase_shares, r.phases):
        assert p.power_w == pytest.approx(90_000.0 * share, rel=1e-6)
        assert p.power_factor == pytest.approx(0.95)
        assert p.current_a == pytest.approx(p.power_w / 0.95 / 120.0, rel=1e-5)
        assert p.apparent_va == pytest.approx(p.power_w / 0.95, rel=1e-6)
    assert r.total_current_a == pytest.approx(sum(p.current_a for p in r.phases), rel=1e-5)


def test_negative_power_is_export():
    sim = SimShellyPro3EM(lambda: -12.0, voltage_noise_v=0.0)
    r = sm.decode_reading(*sim_blocks(sim), low_word_first=True)
    assert r.total_power_w == pytest.approx(-12_000.0)
    assert all(p.power_factor < 0 and p.current_a > 0 for p in r.phases)


@pytest.mark.parametrize("low_word_first", [True, False])
def test_word_order_is_detected_from_the_voltages(low_word_first):
    sim = SimShellyPro3EM(lambda: 40.0, low_word_first=low_word_first)
    _, phases = sim_blocks(sim)
    assert sm.detect_word_order(phases) is low_word_first
    # Decoding with the wrong order gives no plausible voltage: refused, not used.
    with pytest.raises(sm.InvalidReading):
        sm.decode_reading(*sim_blocks(sim), low_word_first=not low_word_first)


def test_word_order_undecided_when_both_orders_agree():
    # Equal words read the same either way (0x43004300 = 128.25 V): nothing to decide.
    block = [0x4300, 0x4300] + [0] * 8
    assert sm.detect_word_order([block, block, block]) is None


def test_a_dead_meter_has_no_word_order():
    zeros = [[0] * 10] * 3          # the meter is powered from phase A: a live one is never all 0 V
    with pytest.raises(sm.InvalidReading, match="no plausible mains voltage"):
        sm.detect_word_order(zeros)


def test_one_dead_phase_is_fine():
    sim = SimShellyPro3EM(lambda: 10.0, voltage_noise_v=0.0)
    head, phases = sim_blocks(sim)
    phases[2][sm.VOLTAGE:sm.VOLTAGE + 2] = sm.float_to_registers(0.0, low_word_first=True)
    assert sm.decode_reading(head, phases, low_word_first=True).phases[2].voltage_v == 0.0


def _with(block, offset, value):
    block = list(block)
    block[offset:offset + 2] = sm.float_to_registers(value, low_word_first=True)
    return block


@pytest.mark.parametrize("phase, offset, value, match", [
    (0, sm.VOLTAGE, 900.0, "voltages out of range"),
    (1, sm.VOLTAGE, -5.0, "voltages out of range"),
    (0, sm.VOLTAGE, math.nan, "voltages out of range"),
    (1, sm.CURRENT, math.inf, "phase B current"),
    (2, sm.POWER, 5e6, "phase C active power"),
    (0, sm.APPARENT, -3e6, "phase A apparent power"),
    (1, sm.POWER_FACTOR, 1.5, "phase B power factor"),
])
def test_implausible_values_are_refused(phase, offset, value, match):
    sim = SimShellyPro3EM(lambda: 30.0, voltage_noise_v=0.0)
    head, phases = sim_blocks(sim)
    phases[phase] = _with(phases[phase], offset, value)
    with pytest.raises(sm.InvalidReading, match=match):
        sm.decode_reading(head, phases, low_word_first=True)


@pytest.mark.parametrize("offset, value", [(sm.TOTAL_POWER, math.nan), (sm.TOTAL_POWER, 1e8),
                                           (sm.TOTAL_CURRENT, -1e5), (sm.TOTAL_APPARENT, math.inf)])
def test_implausible_totals_are_refused(offset, value):
    sim = SimShellyPro3EM(lambda: 30.0)
    head, phases = sim_blocks(sim)
    with pytest.raises(sm.InvalidReading, match="total"):
        sm.decode_reading(_with(head, offset, value), phases, low_word_first=True)


@pytest.mark.parametrize("phase", [0, 1, 2])
def test_a_phase_meter_error_discards_the_reading(phase):
    sim = SimShellyPro3EM(lambda: 30.0)
    head, phases = sim_blocks(sim)
    head[sm.PHASE_ERRORS + phase] = 1
    with pytest.raises(sm.InvalidReading, match=f"phase {'ABC'[phase]}"):
        sm.decode_reading(head, phases, low_word_first=True)


def test_neutral_and_phase_sequence_flags_are_warnings_only():
    sim = SimShellyPro3EM(lambda: 30.0)
    head, phases = sim_blocks(sim)
    head[sm.NEUTRAL_ERROR] = head[sm.PHASE_SEQUENCE_ERROR] = 1
    r = sm.decode_reading(head, phases, low_word_first=True)
    assert r.warnings == ("neutral meter error", "phase sequence error")
    assert r.total_power_w == pytest.approx(30_000.0)


def test_wrong_register_counts_are_refused():
    sim = SimShellyPro3EM(lambda: 30.0)
    head, phases = sim_blocks(sim)
    with pytest.raises(sm.InvalidReading):
        sm.decode_reading(head[:-1], phases, low_word_first=True)
    with pytest.raises(sm.InvalidReading):
        sm.decode_reading(head, phases[:2], low_word_first=True)


# ---------------------------------------------------------------- the simulated meter

def test_simulator_serves_only_documented_registers():
    sim = SimShellyPro3EM(lambda: 30.0)
    base = sim.base
    for offset, count in (sm.HEAD_BLOCK, *sm.PHASE_BLOCKS):
        assert len(sim.registers(base + offset, count)) == count
    for address, count in ((base + 17, 1), (base + 10, 10), (base + 35, 5), (base + 75, 1), (base + 80, 1),
                           (base - 1, 2), (1000, 17), (0, 1)):
        with pytest.raises(sm.ModbusExceptionResponse) as error:
            sim.registers(address, count)
        assert error.value.code == sm.ILLEGAL_DATA_ADDRESS
    for count in (0, 126):
        with pytest.raises(sm.ModbusExceptionResponse) as error:
            sim.registers(base, count)
        assert error.value.code == sm.ILLEGAL_DATA_VALUE
    assert len(DOCUMENTED) == 17 + 3 * 15


def test_simulator_pdus():
    sim = SimShellyPro3EM(lambda: 30.0)
    ok = sim.handle_pdu(struct.pack(">BHH", 4, 31020, 2))
    assert ok[:2] == bytes([4, 4]) and len(ok) == 6
    assert sim.handle_pdu(struct.pack(">BHH", 3, 31020, 2)) == bytes([0x83, sm.ILLEGAL_FUNCTION])  # holding
    assert sim.handle_pdu(struct.pack(">BHH", 4, 31017, 3)) == bytes([0x84, sm.ILLEGAL_DATA_ADDRESS])
    assert sim.handle_pdu(struct.pack(">BHH", 4, 31000, 0)) == bytes([0x84, sm.ILLEGAL_DATA_VALUE])
    assert sim.handle_pdu(bytes([4, 0x79])) == bytes([0x84, sm.ILLEGAL_DATA_VALUE])
    assert sim.handle_pdu(b"") == bytes([0x80, sm.ILLEGAL_FUNCTION])


def test_simulator_refreshes_on_its_cycle_not_per_request():
    t = [0.0]
    loads = iter([10.0, 20.0, 30.0])
    sim = SimShellyPro3EM(lambda: next(loads), update_interval_s=0.5, monotonic=lambda: t[0])
    first = sm.decode_reading(*sim_blocks(sim), low_word_first=True)
    t[0] = 0.4
    assert sm.decode_reading(*sim_blocks(sim), low_word_first=True).total_power_w == first.total_power_w
    t[0] = 0.6
    assert sm.decode_reading(*sim_blocks(sim), low_word_first=True).total_power_w == pytest.approx(20_000.0)


def test_simulator_phase_voltage_from_the_service():
    from types import SimpleNamespace as Service
    assert phase_voltage_v(Service(service_voltage_v=208.0, service_phases=3)) == pytest.approx(120.09, abs=0.01)
    assert phase_voltage_v(Service(service_voltage_v=480.0, service_phases=3)) == pytest.approx(277.13, abs=0.01)
    assert phase_voltage_v(Service(service_voltage_v=240.0, service_phases=1)) == 120.0


def test_simulator_listens_on_loopback_only():
    sim = SimShellyPro3EM(lambda: 1.0)
    for host in ("0.0.0.0", "192.168.33.2", "::"):
        with pytest.raises(ValueError, match="loopback"):
            run(sim.start(host, 0))


def test_simulator_default_port_needs_no_root():
    from edge_router.config import SHELLY_SIM_PORT
    assert SHELLY_SIM_PORT > 1023


# ---------------------------------------------------------------- source-IP allowlisting

@pytest.mark.parametrize("ip", ["127.0.0.1", "192.168.33.2", "10.20.30.40", "172.16.5.4", "169.254.1.2",
                                "::1", "fd00::17", "fe80::1"])
def test_allowed_meter_addresses(ip):
    assert is_allowed_meter_ip(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "2606:4700::1111", "0.0.0.0", "::", "224.0.0.1",
                                "255.255.255.255", "shelly.local", "localhost", " 192.168.33.2", "",
                                "192.168.33.2:502", None, 3232243970])
def test_refused_meter_addresses(ip):
    assert not is_allowed_meter_ip(ip)


def test_the_client_refuses_a_public_or_named_meter():
    for host in ("8.8.8.8", "shelly.example.com"):
        with pytest.raises(ValueError, match="private network or loopback"):
            sm.ShellyModbusClient(host, 502)


@pytest.mark.parametrize("host, allowed", [
    ("127.0.0.1", True), ("127.0.0.2", False), ("::1", True), ("::ffff:127.0.0.1", True),
    ("192.168.33.10", False), ("not-an-ip", False), (None, False)])
def test_simulator_source_allowlist(host, allowed):
    assert SimShellyPro3EM(lambda: 1.0).client_allowed(host) is allowed


def test_simulator_allowlist_takes_networks():
    sim = SimShellyPro3EM(lambda: 1.0, allowed_clients=("192.168.33.0/24",))
    assert sim.client_allowed("192.168.33.77") and not sim.client_allowed("192.168.34.1")
    assert not sim.client_allowed("127.0.0.1")


def test_a_client_outside_the_allowlist_gets_no_answer(fast, caplog):
    async def main():
        sim = SimShellyPro3EM(lambda: 50.0, allowed_clients=("192.168.33.0/24",))
        srv = await sim.start("127.0.0.1", 0)
        client = sm.ShellyModbusClient("127.0.0.1", srv.sockets[0].getsockname()[1], timeout_s=0.5)
        try:
            with pytest.raises(sm.ModbusError):
                await client.read()
            return sim.refused_clients, sim.requests, client.connected
        finally:
            await client.close()
            srv.close()
            await srv.wait_closed()
    with caplog.at_level(logging.WARNING):
        refused, requests, connected = run(main())
    assert refused >= 1 and requests == 0 and not connected
    assert "not in the allowlist" in caplog.text


# ---------------------------------------------------------------- the client against the simulator

async def with_sim(test, *, sim=None, **client_kwargs):
    sim = sim or SimShellyPro3EM(lambda: 75.0, seed=1)
    srv = await sim.start("127.0.0.1", 0)
    client = sm.ShellyModbusClient("127.0.0.1", srv.sockets[0].getsockname()[1], **client_kwargs)
    try:
        return await test(sim, client)
    finally:
        await client.close()
        srv.close()
        await srv.wait_closed()


def test_client_reads_the_simulated_meter():
    async def test(sim, client):
        first = await client.read()
        second = await client.read()
        return first, second, sim.requests, client
    first, second, requests, client = run(with_sim(test))
    for r in (first, second):
        assert r.total_power_w == pytest.approx(75_000.0, rel=1e-6)
        assert all(100.0 < p.voltage_v < 140.0 for p in r.phases)
    assert requests == 8                     # 4 documented blocks per reading, nothing else
    assert client.base == sm.DOCUMENTED_BASE and client.low_word_first is True


def test_client_keeps_one_connection():
    async def test(sim, client):
        await client.read()
        writer = client._writer
        await client.read()
        return writer is not None and writer is client._writer
    assert run(with_sim(test))


def test_client_detects_a_high_word_first_meter():
    async def test(sim, client):
        r = await client.read()
        return r, client.low_word_first
    r, low = run(with_sim(test, sim=SimShellyPro3EM(lambda: 20.0, low_word_first=False)))
    assert low is False and r.total_power_w == pytest.approx(20_000.0)


def test_client_falls_back_to_the_1000_register_base():
    async def test(sim, client):
        r = await client.read()
        return r, client.base
    r, base = run(with_sim(test, sim=SimShellyPro3EM(lambda: 33.0, base=sm.ALTERNATE_BASE)))
    assert base == sm.ALTERNATE_BASE and r.total_power_w == pytest.approx(33_000.0)


def test_a_silent_meter_times_out_and_the_client_reconnects():
    async def test(sim, client):
        await client.read()
        sim.pause()
        started = time.monotonic()
        with pytest.raises(sm.ModbusError, match="no answer within"):
            await client.read()
        waited = time.monotonic() - started
        dropped = not client.connected
        sim.resume()
        r = await client.read()
        return waited, dropped, r
    waited, dropped, r = run(with_sim(test, timeout_s=0.3))
    assert 0.25 <= waited < 1.0 and dropped
    assert r.total_power_w == pytest.approx(75_000.0)


def test_no_meter_listening():
    async def main():
        probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = probe.sockets[0].getsockname()[1]
        probe.close()
        await probe.wait_closed()
        client = sm.ShellyModbusClient("127.0.0.1", port, timeout_s=0.5)
        with pytest.raises(sm.ModbusError, match="connection failed"):
            await client.read()
        return client.connected
    assert run(main()) is False


# ---------------------------------------------------------------- broken servers

def raw_reply(sim, *, transaction=0, protocol=0, unit=None, function=None, data=None, length_delta=0):
    """A server that answers with real register data but lets one field be wrong."""
    def reply(request_transaction, request_unit, pdu):
        response = sim.handle_pdu(pdu)
        if function is not None:
            response = bytes([function]) + response[1:]
        if data is not None:
            response = data
        return sm.MBAP.pack((request_transaction + transaction) & 0xFFFF, protocol,
                            len(response) + 1 + length_delta,
                            request_unit if unit is None else unit) + response
    return reply


async def with_raw_server(reply, test):
    async def handle(reader, writer):
        try:
            while True:
                transaction, _, length, unit = sm.MBAP.unpack(await reader.readexactly(sm.MBAP.size))
                pdu = await reader.readexactly(length - 1)
                writer.write(reply(transaction, unit, pdu))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    client = sm.ShellyModbusClient("127.0.0.1", srv.sockets[0].getsockname()[1], timeout_s=0.5)
    try:
        return await test(client)
    finally:
        await client.close()
        srv.close()
        await srv.wait_closed()


async def read_error(client):
    try:
        await client.read()
    except sm.ModbusError as error:
        return error, client.connected
    raise AssertionError("the read should have failed")


@pytest.mark.parametrize("fields, match", [
    ({"transaction": 1}, "reply to transaction"),
    ({"protocol": 1}, "protocol id"),
    ({"function": 0x03}, "reply has function"),
    ({"data": bytes([4, 2, 0, 0])}, "data bytes"),
    ({"data": bytes([0x84, 0x02, 0x00])}, "malformed exception"),
])
def test_mismatched_replies_drop_the_connection(fields, match):
    sim = SimShellyPro3EM(lambda: 10.0)
    error, connected = run(with_raw_server(raw_reply(sim, **fields), read_error))
    assert match in str(error) and type(error) is sm.ModbusError and not connected


def test_a_reply_longer_than_it_says_is_not_trusted():
    sim = SimShellyPro3EM(lambda: 10.0)
    error, connected = run(with_raw_server(raw_reply(sim, length_delta=-2), read_error))
    assert isinstance(error, sm.ModbusError) and not connected


def test_an_exception_reply_keeps_the_connection():
    sim = SimShellyPro3EM(lambda: 10.0)
    error, connected = run(with_raw_server(raw_reply(sim, data=bytes([0x84, 0x04])), read_error))
    assert isinstance(error, sm.ModbusExceptionResponse) and error.code == 0x04 and connected
    assert "server device failure" in str(error)


def test_another_unit_id_is_used_with_one_warning(caplog):
    sim = SimShellyPro3EM(lambda: 44.0)

    async def test(client):
        return [await client.read() for _ in range(3)]
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        readings = run(with_raw_server(raw_reply(sim, unit=7), test))
    assert all(r.total_power_w == pytest.approx(44_000.0) for r in readings)
    assert caplog.text.count("answers as unit 7") == 1


def test_request_framing():
    """The exact bytes on the wire: MBAP header + read input registers (function 4)."""
    seen = []
    sim = SimShellyPro3EM(lambda: 10.0)

    def reply(transaction, unit, pdu):
        seen.append((transaction, unit, pdu))
        return raw_reply(sim)(transaction, unit, pdu)

    async def test(client):
        await client.read()
    run(with_raw_server(reply, test))
    assert [(u, p) for _, u, p in seen] == [
        (1, struct.pack(">BHH", 4, 31000, 17)), (1, struct.pack(">BHH", 4, 31020, 10)),
        (1, struct.pack(">BHH", 4, 31040, 10)), (1, struct.pack(">BHH", 4, 31060, 10))]
    assert [t for t, _, _ in seen] == [1, 2, 3, 4]


def test_read_arguments_are_checked():
    client = sm.ShellyModbusClient("127.0.0.1", 5020)
    for address, count in ((31000, 0), (31000, 126), (0xFFFF, 2), (-1, 1)):
        with pytest.raises(ValueError):
            run(client.read_input_registers(address, count))
    for bad in ({"port": 0}, {"port": 70000}, {"port": True}):
        with pytest.raises(ValueError):
            sm.ShellyModbusClient("127.0.0.1", **bad)
    with pytest.raises(ValueError):
        sm.ShellyModbusClient("127.0.0.1", 502, unit_id=300)
    with pytest.raises(ValueError):
        sm.ShellyModbusClient("127.0.0.1", 502, timeout_s=0)


# ---------------------------------------------------------------- config

def test_shipped_configs_read_a_physical_shelly():
    """Both configs name the physical meter on the private network (its address is set
    by the home router's DHCP, so only its kind is pinned here) on the Modbus TCP port."""
    for path in (DEFAULT_CONFIG_PATH, DEMO_CONFIG_PATH):
        cfg = load_site_config(path)
        address = ipaddress.ip_address(cfg.shelly_ip)
        assert cfg.ct_source == "shelly_modbus" and address.is_private and not address.is_loopback
        assert cfg.ct_meter_port == 502 and cfg.ct_meter_stale_after_s == 2.0 and cfg.ct_stale_after_s == 2.0
        assert cfg.ct_poll_interval_s < cfg.ct_meter_stale_after_s and cfg.ct_timeout_s < cfg.ct_meter_stale_after_s


def write_config(tmp_path, change):
    data = json.loads(DEFAULT_CONFIG_PATH.read_text())
    change(data["ct_meter"])
    data["server"]["credentials_path"] = data["server"]["session_log_path"] = None
    path = tmp_path / "site_config.json"
    path.write_text(json.dumps(data))
    return path


def test_moving_to_the_physical_meter_takes_only_its_ip(tmp_path):
    cfg = load_site_config(write_config(tmp_path, lambda m: m.update(shelly_ip="192.168.33.2")))
    assert cfg.ct_meter_port == 502 and cfg.ct_meter_label == "the Shelly Pro 3EM at 192.168.33.2:502"
    client = sm.ShellyModbusClient.from_config(cfg)
    assert (client.host, client.port, client.unit_id, client.timeout_s) == ("192.168.33.2", 502, 1, 1.0)


def test_an_explicit_port_wins(tmp_path):
    cfg = load_site_config(write_config(tmp_path, lambda m: m.update(shelly_ip="192.168.33.2", port=1502)))
    assert cfg.ct_meter_port == 1502
    cfg = load_site_config(write_config(tmp_path, lambda m: m.update(port=502)))
    assert cfg.ct_meter_port == 502


def test_ocpp_meter_keeps_the_old_stale_limit(tmp_path):
    cfg = load_site_config(write_config(tmp_path, lambda m: m.update(source="ocpp")))
    assert cfg.ct_stale_after_s == cfg.telemetry_stale_after_s == 15.0
    assert cfg.ct_meter_label == cfg.site_meter_id


@pytest.mark.parametrize("change, match", [
    ({"source": "mqtt"}, "ct_meter.source"),
    ({"shelly_ip": "8.8.8.8"}, "ct_meter.shelly_ip"),
    ({"shelly_ip": "shelly.local"}, "ct_meter.shelly_ip"),
    ({"shelly_ip": 1}, "ct_meter.shelly_ip"),
    ({"port": 0}, "ct_meter.port"),
    ({"port": 65536}, "ct_meter.port"),
    ({"port": "502"}, "ct_meter.port"),
    ({"port": True}, "ct_meter.port"),
    ({"unit_id": 256}, "ct_meter.unit_id"),
    ({"unit_id": 1.0}, "ct_meter.unit_id"),
    ({"stale_after_s": 0}, "ct_meter.stale_after_s"),
    ({"stale_after_s": 61}, "ct_meter.stale_after_s"),
    ({"poll_interval_s": 2.0}, "ct_meter.poll_interval_s"),
    ({"poll_interval_s": 0.05}, "ct_meter.poll_interval_s"),
    ({"timeout_s": 2.0}, "ct_meter.timeout_s"),
    ({"timeout_s": 0}, "ct_meter.timeout_s"),
    ({"timeout_s": None}, "ct_meter.timeout_s"),
    ({"scale_factor": 0}, "ct_meter.scale_factor"),
    ({"scale_factor": -300}, "ct_meter.scale_factor"),
    ({"scale_factor": 10_001}, "ct_meter.scale_factor"),
    ({"scale_factor": "300"}, "ct_meter.scale_factor"),
    ({"scale_factor": True}, "ct_meter.scale_factor"),
    ({"scale_factor": None}, "ct_meter.scale_factor"),
])
def test_bad_ct_meter_settings(tmp_path, change, match):
    with pytest.raises(ConfigError, match=match):
        load_site_config(write_config(tmp_path, lambda m: m.update(change)))


def test_shipped_configs_scale_the_clamps_by_300():
    for path in (DEFAULT_CONFIG_PATH, DEMO_CONFIG_PATH):
        cfg = load_site_config(path)
        assert cfg.ct_scale_factor == 300.0 and not cfg.ct_measures_evs


def test_scale_factor_is_required(tmp_path):
    with pytest.raises(ConfigError, match=r"ct_meter: missing key\(s\) \['scale_factor'\]"):
        load_site_config(write_config(tmp_path, lambda m: m.pop("scale_factor")))


def test_ct_meter_section_is_required(tmp_path):
    data = json.loads(DEFAULT_CONFIG_PATH.read_text())
    del data["ct_meter"]
    path = tmp_path / "site_config.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match="ct_meter"):
        load_site_config(path)


# ---------------------------------------------------------------- stale telemetry -> safe throttle

def test_budget_from_a_fresh_reading(scfg):
    cs, clock = make(scfg)
    cs.record_ct_meter_reading(reading(100.0), 0.004)
    d = cs.plan().decision
    assert not d.telemetry_stale and d.budget_kw == pytest.approx(480.0 - 100.0)
    assert cs.site_load_kw == pytest.approx(100.0)


def test_safe_throttle_after_two_seconds_without_a_reading(scfg, caplog):
    cs, clock = make(scfg)
    cs.record_ct_meter_reading(reading(100.0), 0.004)
    cs.plan()
    clock.advance(1.9)
    assert not cs.plan().decision.telemetry_stale              # still within 2.0 s
    clock.advance(0.2)                                         # 2.1 s: packets stopped
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        d = cs.plan().decision
    assert d.telemetry_stale and d.budget_kw == scfg.stale_floor_kw
    assert cs.telemetry_state == "stale"
    assert "NEC 625.42 safe-throttle: no Modbus reading from the Shelly Pro 3EM at 127.0.0.1:5020" in caplog.text
    cs.record_ct_meter_reading(reading(100.0), 0.004)          # readings return
    d = cs.plan().decision
    assert not d.telemetry_stale and d.budget_kw == pytest.approx(380.0)


def test_failed_polls_do_not_refresh_the_reading(scfg, caplog):
    cs, clock = make(scfg)
    cs.record_ct_meter_reading(reading(100.0), 0.004)
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        for _ in range(5):
            clock.advance(0.5)
            cs.record_ct_meter_failure(sm.ModbusError("no answer within 1 s"))
    assert cs.plan().decision.telemetry_stale                  # 2.5 s since the last good reading
    assert cs.ct_meter.polls_failed == 5 and cs.ct_meter.consecutive_failures == 5
    assert caplog.text.count("Modbus TCP: cannot read") == 1    # once per outage, not per poll


def test_invalid_readings_count_as_no_reading(scfg):
    cs, clock = make(scfg)
    cs.record_ct_meter_reading(reading(50.0), 0.004)
    clock.advance(2.5)
    cs.record_ct_meter_failure(sm.InvalidReading("meter error flag set on phase A"))
    assert cs.plan().decision.telemetry_stale
    assert cs.ct_meter.last_error == "meter error flag set on phase A"


def test_no_reading_since_startup_is_the_safe_floor(scfg):
    cs, clock = make(scfg)
    assert cs.plan().decision.budget_kw == scfg.stale_floor_kw
    clock.advance(60)
    d = cs.plan().decision
    assert d.telemetry_stale and d.budget_kw == scfg.stale_floor_kw and cs.telemetry_state == "missing"


def test_safe_throttle_cuts_the_cars(scfg):
    from test_server import FakeCharger, cycle, plug
    cs, clock = make(scfg)
    FakeCharger(cs, "CP_1")
    FakeCharger(cs, "CP_2")
    plug(cs, "CP_1", soc=20.0)
    plug(cs, "CP_2", soc=60.0)
    cs.record_ct_meter_reading(reading(100.0), 0.004)
    run(cycle(cs))
    assert sum(cs.last_plan.send_w.values()) == 2 * gateway.watts_floor(scfg.max_charger_kw)
    clock.advance(2.1)
    run(cycle(cs))
    assert sum(cs.last_plan.send_w.values()) <= gateway.watts_floor(scfg.stale_floor_kw)
    assert "NEC 625.42 safe floor" in cs._summary(cs.last_plan)


def test_decide_ev_budget_uses_the_meters_own_limit(cfg, scfg):
    assert gateway.decide_ev_budget(scfg, 100.0, 2.5, None, None, OFF_PEAK).telemetry_stale
    assert not gateway.decide_ev_budget(scfg, 100.0, 1.5, None, None, OFF_PEAK).telemetry_stale
    assert not gateway.decide_ev_budget(cfg, 100.0, 2.5, None, None, OFF_PEAK).telemetry_stale   # OCPP: 15 s


def test_ocpp_meter_values_are_ignored_with_a_shelly(scfg, caplog):
    from test_server import FakeCharger
    cs, _ = make(scfg)
    FakeCharger(cs, "SITE_METER")
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        site_load(cs, 300.0)
        site_load(cs, 310.0)
    assert cs.site_load_kw is None and cs.last_meter_timestamp is None
    assert caplog.text.count("ignored") == 1


def test_shelly_readings_need_the_shelly_source(cfg):
    cs, _ = make(cfg)
    assert cs.ct_meter is None
    with pytest.raises(RuntimeError):
        cs.record_ct_meter_reading(reading(10.0), 0.001)
    with pytest.raises(RuntimeError):
        cs.record_ct_meter_failure(sm.ModbusError("x"))


def test_over_panel_and_negative_alerts_work_from_modbus(scfg, caplog):
    cs, _ = make(scfg)
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        cs.record_ct_meter_reading(reading(650.0), 0.004)
        cs.record_ct_meter_reading(reading(-20.0), 0.004)
    assert "above the 600.0 kW panel limit" in caplog.text and "(negative)" in caplog.text
    assert cs.plan().decision.budget_kw == 0.0


def test_the_watchdog_wakes_the_loop_when_readings_stop(scfg):
    """The safe floor applies as soon as the reading is stale, not up to one allocation
    interval later: the last reading arms a timer that wakes the allocation loop."""
    cfg = dataclasses.replace(scfg, allocation_interval_s=30.0, ct_poll_interval_s=0.1, ct_timeout_s=0.2,
                              ct_meter_stale_after_s=0.3)

    async def main():
        cs = server.CentralSystem(cfg, clock=lambda: OFF_PEAK)
        waiter = asyncio.create_task(cs.wait_for_next_cycle())
        await asyncio.sleep(0)
        started = time.monotonic()
        cs.record_ct_meter_reading(reading(100.0), 0.004)
        await asyncio.wait_for(waiter, 5.0)
        return time.monotonic() - started, cs.plan().decision
    elapsed, decision = run(main())
    assert 0.3 <= elapsed < 1.5
    assert decision.telemetry_stale and decision.budget_kw == cfg.stale_floor_kw


def test_each_reading_rearms_the_watchdog(scfg):
    cfg = dataclasses.replace(scfg, ct_poll_interval_s=0.1, ct_timeout_s=0.2, ct_meter_stale_after_s=0.3)

    async def main():
        cs = server.CentralSystem(cfg, clock=lambda: OFF_PEAK)
        cs.record_ct_meter_reading(reading(100.0), 0.004)
        first = cs._stale_watchdog
        cs.record_ct_meter_reading(reading(100.0), 0.004)
        second = cs._stale_watchdog
        second.cancel()
        return first, second
    first, second = run(main())
    assert first is not second and first.cancelled()


def test_poller_end_to_end_with_link_loss(fast, caplog):
    """The real client polls the simulated meter over 127.0.0.1: live readings set the
    budget; cutting the link drops it to the safe floor within stale_after_s; restoring
    it brings the readings back."""
    async def main():
        load = {"kw": 150.0}
        sim = SimShellyPro3EM(lambda: load["kw"], update_interval_s=0.0, seed=3)
        srv = await sim.start("127.0.0.1", 0)
        cfg = dataclasses.replace(fast, shelly_port=srv.sockets[0].getsockname()[1])
        cs = server.CentralSystem(cfg, clock=lambda: OFF_PEAK)
        task = asyncio.create_task(sm.ct_meter_poller(cs, sm.ShellyModbusClient.from_config(cfg)))
        try:
            await until(lambda: cs.site_load_kw is not None)
            live = cs.plan().decision
            load["kw"] = 200.0
            await until(lambda: abs(cs.site_load_kw - 200.0) < 1e-3)
            snapshot = cs.ct_meter.snapshot()
            sim.pause()
            cut_at = time.monotonic()
            await until(lambda: cs.plan().decision.telemetry_stale, timeout=3.0)
            stale_after = time.monotonic() - cut_at
            throttled = cs.plan().decision
            sim.resume()
            await until(lambda: not cs.plan().decision.telemetry_stale, timeout=3.0)
            return live, snapshot, stale_after, throttled, cs.ct_meter
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            srv.close()
            await srv.wait_closed()
    with caplog.at_level(logging.INFO, logger="edge_ocpp_router"):
        live, snapshot, stale_after, throttled, monitor = run(main())
    assert not live.telemetry_stale and live.budget_kw == pytest.approx(480.0 - 150.0)
    assert snapshot["state"] == "ok" and snapshot["total"]["power_kw"] == pytest.approx(200.0)
    assert 0.0 < snapshot["latency_ms"] < 300.0 and snapshot["register_base"] == 31000
    assert snapshot["word_order"] == "low word first"
    assert stale_after <= 0.6 + 0.3                     # stale_after_s, give or take a poll
    assert throttled.telemetry_stale and throttled.budget_kw == fast.stale_floor_kw
    assert monitor.polls_failed >= 1 and monitor.consecutive_failures == 0
    assert "first reading from the Shelly Pro 3EM" in caplog.text
    assert "cannot read" in caplog.text and "restored after" in caplog.text
    assert "NEC 625.42 safe-throttle" in caplog.text


def test_poller_survives_an_unexpected_error(fast, caplog):
    class Broken:
        base = low_word_first = None

        def __init__(self):
            self.calls = 0

        async def read(self):
            self.calls += 1
            raise KeyError("bug")

        async def close(self):
            self.closed = True

    async def main():
        cs = server.CentralSystem(fast, clock=lambda: OFF_PEAK)
        client = Broken()
        task = asyncio.create_task(sm.ct_meter_poller(cs, client))
        await until(lambda: client.calls >= 3)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return client, cs
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        client, cs = run(main())
    assert client.closed and cs.ct_meter.polls_failed >= 3
    assert "unexpected error polling" in caplog.text


# ---------------------------------------------------------------- dashboard card

def test_state_shows_the_ct_meter(scfg):
    cs, clock = make(scfg)
    state = strict_json(dashboard.build_state(cs))
    assert state["ct_meter"]["enabled"] and state["ct_meter"]["state"] == "waiting"
    assert state["ct_meter"]["phases"] == [] and state["ct_meter"]["total"] is None
    cs.record_ct_meter_reading(reading(90.0, voltage=121.4), 0.0123, base=31000, low_word_first=True)
    cs.plan()
    ct = strict_json(dashboard.build_state(cs))["ct_meter"]
    assert ct["model"] == "Shelly Pro 3EM" and ct["transport"] == "Modbus TCP"
    assert (ct["ip"], ct["port"], ct["unit_id"], ct["simulated"]) == ("127.0.0.1", 5020, 1, True)
    assert ct["state"] == "ok" and ct["latency_ms"] == 12.3 and ct["stale_after_s"] == 2.0
    assert [p["name"] for p in ct["phases"]] == ["A", "B", "C"]
    assert ct["phases"][0]["voltage_v"] == 121.4 and ct["phases"][0]["power_kw"] == pytest.approx(30.0)
    assert ct["phases"][0]["current_a"] == pytest.approx(30_000 / 0.95 / 121.4, abs=0.01)
    assert ct["total"]["power_kw"] == pytest.approx(90.0) and ct["meter_time"] == "2025-12-06T05:46:40Z"
    clock.advance(2.5)
    state = strict_json(dashboard.build_state(cs))
    assert state["ct_meter"]["state"] == "stale" and state["ct_meter"]["age_s"] == 2.5
    assert state["telemetry"]["stale_after_s"] == 2.0


def test_state_without_a_shelly(cfg):
    cs, _ = make(cfg)
    state = strict_json(dashboard.build_state(cs))
    assert state["ct_meter"] == {"enabled": False, "source": "ocpp", "meter_id": "SITE_METER"}
    assert state["telemetry"]["stale_after_s"] == 15.0


def test_dashboard_page_has_the_ct_card():
    html = dashboard.DASHBOARD_HTML.read_bytes()
    for marker in (b"CT Meter Telemetry (Modbus TCP)", b'id="ct-card"', b'id="ct-phases"', b'id="ct-latency"',
                   b'id="ct-building"', b"ct.total.building_kw", b"ct.scale_factor",
                   b'id="ct-alarm"', b'id="ct-cut-btn"', b"NEC 625.42 safe-throttle", b"/api/demo/meter-link",
                   b"renderCtMeter(s.ct_meter"):
        assert marker in html, marker
    assert dashboard.page_assets(html)["offline_ready"]          # still air-gapped


def sim_demo(cs):
    sim = SimShellyPro3EM(lambda: 100.0)
    return DemoController(cs, SimSiteMeter("SITE_METER", 420.0, quiet=True), shelly_sim=sim), sim


def test_meter_link_endpoint(scfg, caplog):
    cs, _ = make(scfg)
    demo, sim = sim_demo(cs)
    app = dashboard.Dashboard(cs, demo=demo)
    assert strict_json(dashboard.build_state(cs, demo=demo))["demo"]["meter_link"] == {"available": True,
                                                                                       "connected": True}
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        status, _, body, _ = respond(app, "POST", "/api/demo/meter-link", b'{"connected": false}')
    assert status == 200 and sim.paused and json.loads(body)["demo"]["meter_link"]["connected"] is False
    assert "Modbus link to the simulated Shelly Pro 3EM cut" in caplog.text
    assert respond(app, "POST", "/api/demo/meter-link", b'{"connected": true}')[0] == 200 and not sim.paused


@pytest.mark.parametrize("body", [b"{}", b'{"connected": "no"}', b'{"connected": 0}', b'{"connected": null}'])
def test_meter_link_endpoint_rejects_bad_bodies(scfg, body):
    cs, _ = make(scfg)
    demo, sim = sim_demo(cs)
    assert respond(dashboard.Dashboard(cs, demo=demo), "POST", "/api/demo/meter-link", body)[0] == 400
    assert not sim.paused


def test_meter_link_needs_a_simulated_meter(cfg):
    cs, _ = make(cfg)
    demo = DemoController(cs, SimSiteMeter("SITE_METER", 420.0, quiet=True))
    status, _, body, _ = respond(dashboard.Dashboard(cs, demo=demo), "POST", "/api/demo/meter-link",
                                 b'{"connected": false}')
    assert status == 400 and "no simulated Modbus meter" in json.loads(body)["error"]
    assert demo.state()["meter_link"] == {"available": False, "connected": False}


def test_meter_link_does_not_exist_on_a_live_site(scfg):
    cs, _ = make(scfg)
    assert respond(dashboard.Dashboard(cs), "POST", "/api/demo/meter-link", b'{"connected": false}')[0] == 404


def test_safe_floor_is_enforced_to_the_watt(scfg):
    """On stale telemetry no cut is held back as "within CT accuracy": there is no CT
    reading to be noisy, and the floor is a hard limit. Found live: two cars at
    2000 W + 1747 W stayed there against a 2.0 kW floor."""
    from test_server import FakeCharger, cycle, plug, power
    cfg = dataclasses.replace(scfg, ct_accuracy_pct=0.5)      # tolerance 2.4 kW on this site
    cs, clock = make(cfg)
    for cid, soc in (("CP_1", 20.0), ("CP_2", 25.0)):
        FakeCharger(cs, cid)
        plug(cs, cid, soc=soc)
    sessions = [cs.chargers[c].connector(1).session for c in ("CP_1", "CP_2")]
    cs.record_ct_meter_reading(reading(476.0), 0.004)          # budget 4 kW: 2 kW each
    run(cycle(cs))
    for cid, session in zip(("CP_1", "CP_2"), sessions):
        power(cs, cid, session.accepted_w)
    cs.record_ct_meter_reading(reading(476.0), 0.004)          # the clamps do not see the cars
    run(cycle(cs))
    assert [s.accepted_w for s in sessions] == [2000, 2000]
    clock.advance(2.1)                                         # readings stop
    run(cycle(cs))
    run(cycle(cs))
    assert cs.last_plan.decision.telemetry_stale and cs.last_plan.decision.budget_kw == 2.0
    # One car stops (a 2 kW cut, within the 2.4 kW tolerance): it must still be sent.
    assert sorted(s.accepted_w for s in sessions) == [0, 2000]


def test_safe_floor_cut_that_does_not_stop_the_car(scfg):
    """2.5 kW -> 2.0 kW is a 500 W cut, well within the 2.4 kW CT tolerance, and not a
    stop: on fresh telemetry it may be held, on stale telemetry it must go out."""
    from test_server import FakeCharger, cycle, plug, power
    cfg = dataclasses.replace(scfg, ct_accuracy_pct=0.5)
    cs, clock = make(cfg)
    FakeCharger(cs, "CP_1")
    plug(cs, "CP_1", soc=20.0)
    session = cs.chargers["CP_1"].connector(1).session
    cs.record_ct_meter_reading(reading(477.5), 0.004)          # budget 2.5 kW
    run(cycle(cs))
    power(cs, "CP_1", session.accepted_w)
    cs.record_ct_meter_reading(reading(477.5), 0.004)
    run(cycle(cs))
    assert session.accepted_w == 2500
    clock.advance(2.1)
    run(cycle(cs))
    assert cs.last_plan.decision.telemetry_stale and session.accepted_w == 2000


def test_a_meter_that_hangs_up_is_reported_plainly():
    async def hang_up(reader, writer):
        await reader.readexactly(sm.MBAP.size)
        writer.close()

    async def main():
        srv = await asyncio.start_server(hang_up, "127.0.0.1", 0)
        client = sm.ShellyModbusClient("127.0.0.1", srv.sockets[0].getsockname()[1], timeout_s=0.5)
        try:
            with pytest.raises(sm.ModbusError, match="the meter closed the connection"):
                await client.read()
            return client.connected
        finally:
            srv.close()
            await srv.wait_closed()
    assert run(main()) is False


# ---------------------------------------------------------------- scale factor: the clamps measure part of the building

def scaled(scfg):
    return dataclasses.replace(scfg, ct_scale_factor=300.0)


def two_cars_drawing(cs, watts):
    from test_server import FakeCharger, plug, power
    for cid in ("CP_1", "CP_2"):
        FakeCharger(cs, cid)
        plug(cs, cid, soc=30.0)
        power(cs, cid, watts)


def test_reading_is_scaled_to_the_building_and_the_cars_are_not_subtracted(scfg):
    """0.2 kW on the clamps x 300 = a 60 kW building. The cars are not on the clamped
    circuits, so their 20 kW is added for the site total and NOT subtracted from the
    other loads (subtracting it would leave 40 kW and over-allocate by 20 kW)."""
    cs, _ = make(scaled(scfg))
    two_cars_drawing(cs, 10_000)
    cs.record_ct_meter_reading(reading(0.2), 0.004)
    plan = cs.plan()
    assert cs.ct_load_kw == pytest.approx(60.0)
    assert plan.other_load_kw == pytest.approx(60.0)
    assert plan.site_load_kw == cs.site_load_kw == pytest.approx(80.0)
    assert plan.decision.budget_kw == pytest.approx(600.0 - 120.0 - 60.0)


def test_other_loads_are_rounded_up_to_a_watt(scfg):
    cs, _ = make(scaled(scfg))
    cs.record_ct_meter_reading(reading(0.10000001), 0.004)     # 30.000003 kW
    assert cs.plan().other_load_kw == pytest.approx(30.001)


def test_scale_factor_one_is_the_reading_as_is(scfg):
    cs, _ = make(scfg)
    two_cars_drawing(cs, 10_000)
    cs.record_ct_meter_reading(reading(60.0), 0.004)
    assert cs.plan().other_load_kw == pytest.approx(60.0) and cs.site_load_kw == pytest.approx(80.0)


def test_cars_without_a_recent_reading_are_not_in_the_site_total(scfg):
    from test_server import FakeCharger, plug, power
    cs, clock = make(scaled(scfg))
    FakeCharger(cs, "CP_1")
    plug(cs, "CP_1", soc=30.0)
    power(cs, "CP_1", 7_000)
    clock.advance(scfg.telemetry_stale_after_s + 1)
    cs.record_ct_meter_reading(reading(0.2), 0.004)
    assert cs.site_load_kw == pytest.approx(60.0)


def test_over_panel_counts_the_building_and_the_cars(scfg, caplog):
    """585 kW of building is under the 600 kW panel limit alone, over it with 20 kW of cars."""
    cs, _ = make(scaled(scfg))
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        cs.record_ct_meter_reading(reading(1.95), 0.004)
    assert "panel limit" not in caplog.text
    two_cars_drawing(cs, 10_000)
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        cs.record_ct_meter_reading(reading(1.95), 0.004)
    assert "the site draws 605.0 kW, above the 600.0 kW panel limit" in caplog.text
    assert cs.plan().decision.budget_kw == 0.0


def test_a_negative_clamp_reading_is_scaled_and_alerts(scfg, caplog):
    cs, _ = make(scaled(scfg))
    two_cars_drawing(cs, 10_000)
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        cs.record_ct_meter_reading(reading(-0.05), 0.004)
    assert cs.site_load_kw == pytest.approx(5.0)       # with the cars the site is positive; the CT is not
    assert "the CT reads -15.0 kW (negative)" in caplog.text
    assert cs.plan().decision.budget_kw == 0.0
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        cs.record_ct_meter_reading(reading(0.1), 0.004)
    assert "the CT reads positive again (30.0 kW)" in caplog.text


def test_the_ocpp_site_meter_is_never_scaled(cfg):
    """The OCPP site meter is on the main feeder: the whole site, cars included, as is."""
    from test_server import FakeCharger, plug, power, site_load
    cs, _ = make(dataclasses.replace(cfg, ct_scale_factor=300.0))
    assert cfg.ct_measures_evs
    FakeCharger(cs, "SITE_METER")
    FakeCharger(cs, "CP_1")
    plug(cs, "CP_1", soc=30.0)
    power(cs, "CP_1", 10_000)
    site_load(cs, 100.0)
    plan = cs.plan()
    assert cs.ct_load_kw == cs.site_load_kw == pytest.approx(100.0)
    assert plan.other_load_kw == pytest.approx(90.0)


def test_state_shows_the_scaled_building_load(scfg):
    cs, _ = make(scaled(scfg))
    cs.record_ct_meter_reading(reading(0.15), 0.004)
    cs.plan()
    state = strict_json(dashboard.build_state(cs))
    ct = state["ct_meter"]
    assert ct["scale_factor"] == 300.0
    assert ct["total"]["power_kw"] == pytest.approx(0.15) and ct["total"]["building_kw"] == pytest.approx(45.0)
    assert state["site"]["site_load_kw"] == pytest.approx(45.0)


class _DrawingCharger:
    def power_w(self):
        return 7_000.0


def test_simulated_clamps_read_the_building_without_the_cars_divided_by_the_scale_factor():
    meter = SimSiteMeter("SITE_METER", 420.0, chargers=[_DrawingCharger()], quiet=True)
    assert meter.sample_kw() == pytest.approx(427.0)          # main feeder: cars included
    assert meter.sample_building_kw() == pytest.approx(420.0)
    assert meter.clamp_kw(300.0) == pytest.approx(1.4)
    sim = SimShellyPro3EM(lambda: meter.clamp_kw(300.0), phase_voltage_v=277.0, voltage_noise_v=0.0)
    r = sm.decode_reading(*sim_blocks(sim), low_word_first=True)
    assert r.total_power_w * 300.0 / 1000.0 == pytest.approx(420.0, rel=1e-5)


def test_simulated_meter_round_trip_through_the_router(scfg):
    """The simulator divides by the scale factor and the router multiplies it back: the
    router's other loads are the simulated building's, with the cars kept out."""
    cfg = scaled(scfg)
    meter = SimSiteMeter("SITE_METER", 333.0, chargers=[_DrawingCharger()], quiet=True)
    sim = SimShellyPro3EM(lambda: meter.clamp_kw(cfg.ct_scale_factor), phase_voltage_v=277.0)
    cs, _ = make(cfg)
    cs.record_ct_meter_reading(sm.decode_reading(*sim_blocks(sim), low_word_first=True), 0.004)
    assert cs.plan().other_load_kw == pytest.approx(333.0, abs=0.01)


# ---------------------------------------------------------------- demo HVAC spike with a physical Shelly

def physical_demo(scfg):
    """The demo polling a PHYSICAL Shelly (non-loopback IP), clamps scaled by 300."""
    cfg = dataclasses.replace(scaled(scfg), shelly_ip="10.0.0.230")
    cs, clock = make(cfg)
    meter = SimSiteMeter("SITE_METER", 420.0, quiet=True)
    return cs, clock, meter, DemoController(cs, meter, shelly_sim=None)


def test_hvac_spike_on_a_physical_meter_takes_the_cars_to_zero(scfg, caplog):
    """A 1.5 kW hair dryer on the clamps x 300 = a 450 kW building; + the 150 kW HVAC
    spike = 600 kW, the whole panel: nothing is left for the EVs (the 120 kW margin is
    already gone), so every car is cut to 0 W."""
    from test_server import FakeCharger, cycle, plug, power
    cs, clock, meter, demo = physical_demo(scfg)
    assert demo.spike_on_physical_meter and demo.state()["spike_on_physical_meter"]
    for cid, soc in (("CP_1", 20.0), ("CP_2", 40.0), ("CP_3", 60.0)):
        FakeCharger(cs, cid)
        plug(cs, cid, soc=soc)
    sessions = [cs.chargers[c].connector(1).session for c in ("CP_1", "CP_2", "CP_3")]
    cs.record_ct_meter_reading(reading(1.5), 0.004)                # hair dryer: 450 kW building
    run(cycle(cs))
    assert cs.last_plan.decision.budget_kw == pytest.approx(30.0)
    assert sum(s.accepted_w for s in sessions) == 30_000
    for cid, s in zip(("CP_1", "CP_2", "CP_3"), sessions):
        power(cs, cid, s.accepted_w)

    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        demo.spike()
        cs.record_ct_meter_reading(reading(1.5), 0.004)            # the next poll
    assert "added to the physical meter's building load" in caplog.text
    assert cs.ct_load_kw == pytest.approx(600.0)
    run(cycle(cs))
    assert cs.last_plan.other_load_kw == pytest.approx(600.0)
    assert cs.last_plan.decision.budget_kw == 0.0
    assert [s.accepted_w for s in sessions] == [0, 0, 0]
    state = strict_json(dashboard.build_state(cs))
    assert state["ct_meter"]["simulated_extra_kw"] == 150.0
    assert state["ct_meter"]["total"]["building_kw"] == pytest.approx(450.0)   # the clamps' own share

    meter.spike_until = time.monotonic() - 1.0                     # the spike ends
    cs.record_ct_meter_reading(reading(1.5), 0.004)
    run(cycle(cs))
    assert cs.ct_load_kw == pytest.approx(450.0) and cs.last_plan.decision.budget_kw == pytest.approx(30.0)
    assert strict_json(dashboard.build_state(cs))["ct_meter"]["simulated_extra_kw"] == 0.0


def test_spike_reaches_the_router_through_the_simulated_meter_once(scfg):
    """With the simulated Shelly the spike is in the clamp reading already: no extra hook,
    so it is not counted twice."""
    cfg = scaled(scfg)
    cs, _ = make(cfg)
    meter = SimSiteMeter("SITE_METER", 420.0, quiet=True)
    sim = SimShellyPro3EM(lambda: meter.clamp_kw(cfg.ct_scale_factor), phase_voltage_v=277.0)
    demo = DemoController(cs, meter, shelly_sim=sim)
    assert not demo.spike_on_physical_meter and cs.simulated_extra_load_kw is None
    demo.spike()
    cs.record_ct_meter_reading(sm.decode_reading(*sim_blocks(sim), low_word_first=True), 0.004)
    assert cs.ct_load_kw == pytest.approx(570.0, abs=0.01)


def test_spike_hook_is_not_used_with_the_ocpp_meter(cfg):
    cs, _ = make(cfg)
    demo = DemoController(cs, SimSiteMeter("SITE_METER", 420.0, quiet=True))
    assert not demo.spike_on_physical_meter and cs.simulated_extra_load_kw is None
    assert "simulated_extra_kw" not in strict_json(dashboard.build_state(cs))["ct_meter"]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -5.0, True, "150", None])
def test_a_bad_simulated_extra_load_is_ignored(scfg, bad):
    cs, _ = make(scaled(scfg))
    cs.simulated_extra_load_kw = lambda: bad
    cs.record_ct_meter_reading(reading(1.5), 0.004)
    assert cs.ct_load_kw == pytest.approx(450.0)


def test_dashboard_shows_the_simulated_spike_on_the_ct_card():
    html = dashboard.DASHBOARD_HTML.read_bytes()
    assert b"ct.simulated_extra_kw" in html and b"HVAC spike (simulated)" in html


def test_demo_simulated_shelly_switch_replaces_a_physical_meter():
    """demo --simulated-shelly: the real meter is unplugged, so read the simulator on
    127.0.0.1:5020 instead of falling to the safe floor."""
    from edge_router.config import SHELLY_SIM_PORT, load_site_config
    from edge_router.sim.demo import DEMO_CONFIG_PATH, with_simulated_shelly
    physical = dataclasses.replace(load_site_config(DEMO_CONFIG_PATH), shelly_ip="10.0.0.230", shelly_port=None)
    simulated = with_simulated_shelly(physical)
    assert (simulated.shelly_ip, simulated.ct_meter_port) == ("127.0.0.1", SHELLY_SIM_PORT)
    assert dataclasses.replace(simulated, shelly_ip=physical.shelly_ip) == physical   # nothing else changed
    with pytest.raises(SystemExit, match="not shelly_modbus"):
        with_simulated_shelly(dataclasses.replace(physical, ct_source="ocpp"))
