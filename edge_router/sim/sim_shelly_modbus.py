"""A simulated Shelly Pro 3EM on Modbus TCP: the meter's input registers, served on
127.0.0.1, so the router's Modbus client runs with no hardware and no root (port 5020;
the physical meter uses the standard 502).

    python -m edge_router.sim.sim_shelly_modbus                     55 kW building, port 5020
    python -m edge_router.sim.sim_shelly_modbus --load-kw 80 --dropout-after 30

The simulated chargers (python -m edge_router.sim.chargers) and the demo start one by
themselves when the config reads the CT from a Shelly on loopback. They feed it the
building load PLUS what the simulated cars draw, so the router sees the whole feeder,
as it would from the real meter.

Like the real meter it answers function code 4 (read input registers) for the
documented EM registers, with floats low word first, and sends the Modbus exception a
meter would for anything else. Connections from addresses not in allowed_clients
(default: this machine only) are closed without an answer. pause() stops all answers,
as a cut cable or a hung meter would, to demonstrate the safe-throttle fallback.
"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import logging
import math
import random
import struct
import time

from edge_router import shelly_modbus as sm
from edge_router.config import DEFAULT_CONFIG_PATH, SHELLY_SIM_PORT, ConfigError, is_loopback_host, load_site_config

log = logging.getLogger("edge_ocpp_router.sim_shelly")

DEFAULT_ALLOWED_CLIENTS = ("127.0.0.1/32", "::1/128")
REGISTER_SPAN = 80                  # the EM block: base .. base + 79
# The documented registers (offsets from the base); the gaps are reserved.
DOCUMENTED = frozenset([*range(0, 17), *range(20, 35), *range(40, 55), *range(60, 75)])
PHASE_FREQUENCY = 13                # offset of a phase's frequency float within its block


class SimShellyPro3EM:
    """power_kw: called with no arguments, returns the whole site's active power in kW
    (negative = export). Sampled at most once per update_interval_s, like a meter that
    measures continuously and refreshes its registers on a cycle, so the four requests
    of one poll see one consistent measurement."""

    def __init__(self, power_kw, *, phase_voltage_v=120.0, power_factor=0.95, frequency_hz=60.0,
                 phase_shares=(0.36, 0.33, 0.31), voltage_noise_v=0.4, update_interval_s=0.5,
                 allowed_clients=DEFAULT_ALLOWED_CLIENTS, low_word_first=True, base=sm.DOCUMENTED_BASE,
                 seed=None, monotonic=time.monotonic, wall_clock=time.time):
        if len(phase_shares) != 3 or not math.isclose(sum(phase_shares), 1.0):
            raise ValueError("phase_shares must be three numbers that add up to 1")
        if not 0.0 < power_factor <= 1.0:
            raise ValueError("power_factor must be in (0, 1]")
        self.power_kw, self.phase_voltage_v, self.power_factor = power_kw, phase_voltage_v, power_factor
        self.frequency_hz, self.phase_shares, self.voltage_noise_v = frequency_hz, tuple(phase_shares), voltage_noise_v
        self.update_interval_s, self.low_word_first, self.base = update_interval_s, low_word_first, base
        self.allowed_clients = tuple(ipaddress.ip_network(net, strict=False) for net in allowed_clients)
        self._rng = random.Random(seed)
        self._monotonic, self._wall_clock = monotonic, wall_clock
        self._registers: dict[int, int] | None = None
        self._sampled_at: float | None = None
        self.paused = False
        self.requests = self.answered = self.refused_clients = 0

    # ------------------------------------------------------------ measurement -> registers

    def measure(self) -> dict[int, int]:
        """{offset: register value} for every documented register, from a fresh sample."""
        total_w = float(self.power_kw()) * 1000.0
        if not math.isfinite(total_w):
            total_w = 0.0
        floats, words = {}, {}
        total_current = total_apparent = 0.0
        for i, share in enumerate(self.phase_shares):
            start = 20 * (i + 1)
            voltage = max(0.0, self.phase_voltage_v + self._rng.uniform(-1.0, 1.0) * self.voltage_noise_v)
            power = total_w * share
            apparent = abs(power) / self.power_factor
            current = apparent / voltage if voltage > 0 else 0.0
            floats.update({start + sm.VOLTAGE: voltage, start + sm.CURRENT: current, start + sm.POWER: power,
                           start + sm.APPARENT: apparent,
                           start + sm.POWER_FACTOR: self.power_factor if power >= 0 else -self.power_factor,
                           start + PHASE_FREQUENCY: self.frequency_hz})
            total_current += current
            total_apparent += apparent
        floats.update({7: 0.0, sm.TOTAL_CURRENT: total_current, sm.TOTAL_POWER: total_w,
                       sm.TOTAL_APPARENT: total_apparent})
        for offset, value in floats.items():
            words[offset], words[offset + 1] = sm.float_to_registers(value, low_word_first=self.low_word_first)
        words[sm.TIMESTAMP], words[sm.TIMESTAMP + 1] = sm.uint32_to_registers(
            int(self._wall_clock()) & 0xFFFFFFFF, low_word_first=self.low_word_first)
        registers = {offset: 0 for offset in DOCUMENTED}       # error flags: all clear
        registers.update(words)
        return registers

    def registers(self, address: int, count: int) -> list[int]:
        """The values a read of `count` registers at `address` returns. Raises
        sm.ModbusExceptionResponse with the code the meter would answer."""
        if not 1 <= count <= sm.MAX_REGISTERS_PER_READ:
            raise sm.ModbusExceptionResponse(sm.READ_INPUT_REGISTERS, sm.ILLEGAL_DATA_VALUE)
        offsets = range(address - self.base, address - self.base + count)
        if any(offset not in DOCUMENTED for offset in offsets):
            raise sm.ModbusExceptionResponse(sm.READ_INPUT_REGISTERS, sm.ILLEGAL_DATA_ADDRESS)
        now = self._monotonic()
        if self._registers is None or now - self._sampled_at >= self.update_interval_s:
            self._registers, self._sampled_at = self.measure(), now
        return [self._registers[offset] for offset in offsets]

    def handle_pdu(self, pdu: bytes) -> bytes:
        """One request PDU (function code + data) -> the response PDU."""
        if not pdu:
            return bytes([sm.EXCEPTION_BIT, sm.ILLEGAL_FUNCTION])
        function = pdu[0]
        if function != sm.READ_INPUT_REGISTERS:
            return bytes([(function | sm.EXCEPTION_BIT) & 0xFF, sm.ILLEGAL_FUNCTION])
        if len(pdu) != 5:
            return bytes([function | sm.EXCEPTION_BIT, sm.ILLEGAL_DATA_VALUE])
        address, count = struct.unpack(">HH", pdu[1:])
        try:
            values = self.registers(address, count)
        except sm.ModbusExceptionResponse as error:
            return bytes([function | sm.EXCEPTION_BIT, error.code])
        return bytes([function, 2 * count]) + struct.pack(f">{count}H", *values)

    # ------------------------------------------------------------ TCP server

    def client_allowed(self, host) -> bool:
        """Is this source address in allowed_clients? An IPv4 address seen as IPv6
        (::ffff:127.0.0.1) counts as the IPv4 address."""
        try:
            address = ipaddress.ip_address(str(host).split("%")[0])
        except ValueError:
            return False
        if address.version == 6 and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        return any(address.version == net.version and address in net for net in self.allowed_clients)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        peer = writer.get_extra_info("peername")
        host = peer[0] if peer else None
        if not self.client_allowed(host):
            self.refused_clients += 1
            log.warning("simulated Shelly: refused a Modbus connection from %s (not in the allowlist)", host)
            writer.close()
            return
        try:
            while True:
                header = await reader.readexactly(sm.MBAP.size)
                transaction, protocol, length, unit = sm.MBAP.unpack(header)
                if protocol != 0 or not 2 <= length <= sm.MAX_PDU_BYTES + 1:
                    return                      # not Modbus TCP: hang up, as a meter would
                pdu = await reader.readexactly(length - 1)
                self.requests += 1
                if self.paused:
                    continue                    # link down: the request is lost, no answer
                response = self.handle_pdu(pdu)
                writer.write(sm.MBAP.pack(transaction, 0, len(response) + 1, unit) + response)
                await writer.drain()
                self.answered += 1
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def start(self, host="127.0.0.1", port=SHELLY_SIM_PORT) -> asyncio.Server:
        """Listen on host:port (loopback only: this is a simulator). port 0 picks a free one."""
        if not is_loopback_host(host):
            raise ValueError(f"the simulated meter listens on loopback only, not {host!r}")
        return await asyncio.start_server(self.handle, host, port)

    def pause(self):
        """Stop answering (the connection stays open, as with a cut cable further on)."""
        if not self.paused:
            log.warning("simulated Shelly: Modbus link cut, no more answers")
        self.paused = True

    def resume(self):
        if self.paused:
            log.warning("simulated Shelly: Modbus link restored")
        self.paused = False


def phase_voltage_v(cfg) -> float:
    """Line-to-neutral voltage of the site's service: 208 V 3-phase -> 120 V."""
    return cfg.service_voltage_v / math.sqrt(3) if cfg.service_phases == 3 else cfg.service_voltage_v / 2


async def serve(sim: SimShellyPro3EM, host, port, *, dropout_after_s=None, quiet=False):
    """Run `sim` until cancelled; pause it after dropout_after_s, if set."""
    server = await sim.start(host, port)
    bound = server.sockets[0].getsockname()[1]
    if not quiet:
        print(f"Simulated Shelly Pro 3EM: Modbus TCP on {host}:{bound} (input registers at {sim.base})",
              flush=True)
    try:
        if dropout_after_s is not None:
            await asyncio.sleep(dropout_after_s)
            sim.pause()
            if not quiet:
                print("Simulated Shelly Pro 3EM: Modbus link cut (dropout)", flush=True)
        await asyncio.Event().wait()
    finally:
        server.close()
        await server.wait_closed()


def main(argv=None):
    try:
        cfg = load_site_config(DEFAULT_CONFIG_PATH)
    except ConfigError as error:
        raise SystemExit(f"config error: {error}")
    default_port = cfg.ct_meter_port if is_loopback_host(cfg.shelly_ip) else SHELLY_SIM_PORT
    parser = argparse.ArgumentParser(description="Simulated Shelly Pro 3EM (Modbus TCP) on loopback")
    parser.add_argument("--host", default="127.0.0.1", help="loopback address to listen on")
    parser.add_argument("--port", type=int, default=default_port,
                        help=f"default {default_port} (ct_meter in site_config.json)")
    parser.add_argument("--load-kw", type=float, default=55.0,
                        help="the building's load; the clamps read it divided by --scale-factor")
    parser.add_argument("--scale-factor", type=float, default=cfg.ct_scale_factor,
                        help=f"default {cfg.ct_scale_factor:g} (ct_meter.scale_factor)")
    parser.add_argument("--noise-pct", type=float, default=2.0, help="random variation, +/- %% per sample")
    parser.add_argument("--phase-voltage", type=float, default=phase_voltage_v(cfg),
                        help="line-to-neutral volts (default from the site's service voltage)")
    parser.add_argument("--allow", action="append", metavar="IP_OR_NETWORK",
                        help="source address allowed to connect (repeatable; default: this machine only)")
    parser.add_argument("--dropout-after", type=float, metavar="SECONDS",
                        help="stop answering after this long (demonstrates the safe-throttle fallback)")
    args = parser.parse_args(argv)
    if not (math.isfinite(args.scale_factor) and args.scale_factor > 0):
        parser.error("--scale-factor must be a positive number")
    rng = random.Random()
    sim = SimShellyPro3EM(lambda: args.load_kw * (1 + rng.uniform(-1.0, 1.0) * args.noise_pct / 100)
                          / args.scale_factor,
                          phase_voltage_v=args.phase_voltage,
                          allowed_clients=args.allow or DEFAULT_ALLOWED_CLIENTS)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(message)s")
    try:
        asyncio.run(serve(sim, args.host, args.port, dropout_after_s=args.dropout_after))
    except (ValueError, OSError) as error:
        raise SystemExit(f"error: {error}")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
