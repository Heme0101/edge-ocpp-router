"""Shelly Pro 3EM three-phase CT meter over Modbus TCP.

The controller budgets from the main-feeder CT reading. With ct_meter.source set to
"shelly_modbus" that reading comes from a Shelly Pro 3EM (e.g. the Pro 3EM-120, with
120 A CTs) polled over Modbus TCP, instead of a site meter that sends OCPP MeterValues.
Plain asyncio and struct, no Modbus library: the router keeps its two dependencies and
runs air-gapped.

Register map (Shelly Gen2 API docs, EM component, "Modbus registers"); input registers,
read with function code 4; a float is an IEEE-754 float32 in two registers:

    31000  uint32   timestamp of the last update (Unix time)
    31002-31004     phase A/B/C meter error (boolean, one register each)
    31005, 31006    neutral meter error, phase sequence error (boolean)
    31011  float    total current, A
    31013  float    total active power, W        <- the CT reading the budget uses
    31015  float    total apparent power, VA
    31020 / 31040 / 31060   phase A / B / C: +0 voltage V, +2 current A,
                            +4 active power W, +6 apparent power VA, +8 power factor

Two things the docs leave open are worked out from the meter's own answers, not guessed:
- Word order of a float: only one order gives a plausible mains voltage, and the meter
  is powered from phase A, so a working meter always reports at least one live phase.
  The first reading decides, and the order is kept from then on.
- Address base: the table lists 31000.., while the docs' modbus_cli example reads the
  same values at 1000... 31000 is tried first; if the meter refuses it as an illegal
  data address, 1000 is used.
Only documented registers are read (four requests per poll), never the reserved gaps
between them, which a meter may refuse.

Security. Modbus TCP has no authentication and no encryption, so:
- the meter address must be an IP literal on a private network or loopback, never a
  host name (config.is_allowed_meter_ip). The client connects to that address only and
  checks that the connected peer is that address;
- every response must match its request (transaction id, protocol id, function code,
  length), or the connection is dropped and opened again;
- a reading must be physically plausible (finite values, mains voltages, no meter error
  flag), or it is discarded.
A discarded reading counts as no reading at all. Once the last good one is older than
ct_meter.stale_after_s (2 s by default), the EV budget drops to the safe floor: the
NEC 625.42 safe-throttle fallback (see CentralSystem.record_ct_meter_reading).
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import struct
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone

from edge_router.config import SiteConfig, is_allowed_meter_ip, is_loopback_host

log = logging.getLogger("edge_ocpp_router")

MODEL = "Shelly Pro 3EM"
READ_INPUT_REGISTERS = 0x04
EXCEPTION_BIT = 0x80
ILLEGAL_FUNCTION, ILLEGAL_DATA_ADDRESS, ILLEGAL_DATA_VALUE = 0x01, 0x02, 0x03
EXCEPTION_NAMES = {ILLEGAL_FUNCTION: "illegal function", ILLEGAL_DATA_ADDRESS: "illegal data address",
                   ILLEGAL_DATA_VALUE: "illegal data value", 0x04: "server device failure",
                   0x06: "server device busy", 0x0A: "gateway path unavailable",
                   0x0B: "gateway target device failed to respond"}
MBAP = struct.Struct(">HHHB")       # transaction id, protocol id (0 = Modbus), length, unit id
MAX_REGISTERS_PER_READ = 125        # Modbus limit for function code 4
MAX_PDU_BYTES = 253

DOCUMENTED_BASE, ALTERNATE_BASE = 31000, 1000
PHASE_NAMES = ("A", "B", "C")
# (offset from the base, register count). Documented registers only.
HEAD_BLOCK = (0, 17)                            # 31000-31016: timestamp, error flags, totals
PHASE_BLOCKS = ((20, 10), (40, 10), (60, 10))   # 31020-31029, 31040-31049, 31060-31069
# Offsets within the head block.
TIMESTAMP, PHASE_ERRORS, NEUTRAL_ERROR, PHASE_SEQUENCE_ERROR = 0, 2, 5, 6
TOTAL_CURRENT, TOTAL_POWER, TOTAL_APPARENT = 11, 13, 15
# Offsets within a phase block.
VOLTAGE, CURRENT, POWER, APPARENT, POWER_FACTOR = 0, 2, 4, 6, 8

# Plausibility limits for anything a Pro 3EM can report on a commercial service.
LIVE_VOLTAGE_V = 50.0               # at or above: the phase is energised
MAX_VOLTAGE_V = 700.0
MAX_CURRENT_A = 2000.0
MAX_POWER_W = 2_000_000.0           # per phase
MAX_ABS_POWER_FACTOR = 1.05         # 1.0, plus measurement error
DEFAULT_LOW_WORD_FIRST = True       # Shelly's documented example ("mixed" order) reads it so
LATENCIES_KEPT = 20


class ModbusError(Exception):
    """The meter could not be read: no connection, no answer in time, or an answer that
    does not match the request."""


class ModbusExceptionResponse(ModbusError):
    """The meter answered with a Modbus exception (e.g. illegal data address)."""

    def __init__(self, function: int, code: int):
        self.function, self.code = function, code
        super().__init__(f"Modbus exception {code:#04x} ({EXCEPTION_NAMES.get(code, 'unknown')}) "
                         f"to function {function:#04x}")


class InvalidReading(ModbusError):
    """The meter answered, but the values cannot be trusted; the reading is discarded."""


# ---------------------------------------------------------------- register decoding

def registers_to_float(first: int, second: int, *, low_word_first: bool) -> float:
    """Two 16-bit registers, in the order read, -> float32."""
    high, low = (second, first) if low_word_first else (first, second)
    return struct.unpack(">f", struct.pack(">HH", high, low))[0]


def registers_to_uint32(first: int, second: int, *, low_word_first: bool) -> int:
    high, low = (second, first) if low_word_first else (first, second)
    return (high << 16) | low


def float_to_registers(value: float, *, low_word_first: bool) -> tuple[int, int]:
    """float32 -> two registers in wire order (the inverse of registers_to_float)."""
    high, low = struct.unpack(">HH", struct.pack(">f", value))
    return (low, high) if low_word_first else (high, low)


def uint32_to_registers(value: int, *, low_word_first: bool) -> tuple[int, int]:
    high, low = (value >> 16) & 0xFFFF, value & 0xFFFF
    return (low, high) if low_word_first else (high, low)


@dataclass(frozen=True)
class PhaseReading:
    voltage_v: float
    current_a: float
    power_w: float
    apparent_va: float
    power_factor: float


@dataclass(frozen=True)
class ShellyReading:
    timestamp: int                      # the meter's Unix time of its last update
    total_current_a: float
    total_power_w: float                # whole site (EVs included); negative = export
    total_apparent_va: float
    phases: tuple[PhaseReading, ...]    # A, B, C
    warnings: tuple[str, ...] = ()      # flags that do not make the power reading wrong


def _voltages(phase_blocks, low_word_first: bool) -> list[float]:
    return [registers_to_float(block[VOLTAGE], block[VOLTAGE + 1], low_word_first=low_word_first)
            for block in phase_blocks]


def plausible_voltages(voltages) -> bool:
    """Mains voltages: every phase between 0 and MAX_VOLTAGE_V, at least one energised."""
    return (all(math.isfinite(v) and 0.0 <= v <= MAX_VOLTAGE_V for v in voltages)
            and any(v >= LIVE_VOLTAGE_V for v in voltages))


def detect_word_order(phase_blocks) -> bool | None:
    """-> True (low word first) or False (high word first): the one order that gives
    plausible voltages. None when both do (e.g. a test pattern), so nothing is decided
    yet. Raises InvalidReading when neither does."""
    low = plausible_voltages(_voltages(phase_blocks, True))
    high = plausible_voltages(_voltages(phase_blocks, False))
    if low and high:
        return None
    if not low and not high:
        raise InvalidReading("no plausible mains voltage in either float word order "
                             "(is this the meter's EM register block?)")
    return low


def decode_reading(head, phase_blocks, *, low_word_first: bool) -> ShellyReading:
    """Registers -> a checked ShellyReading. Raises InvalidReading for values that cannot
    be trusted: a phase meter error, a non-finite or physically impossible number."""
    if len(head) != HEAD_BLOCK[1] or len(phase_blocks) != len(PHASE_BLOCKS) \
            or any(len(block) != count for block, (_, count) in zip(phase_blocks, PHASE_BLOCKS)):
        raise InvalidReading("wrong number of registers")

    def f32(block, offset):
        return registers_to_float(block[offset], block[offset + 1], low_word_first=low_word_first)

    errors = [name for i, name in enumerate(PHASE_NAMES) if head[PHASE_ERRORS + i]]
    if errors:
        raise InvalidReading(f"meter error flag set on phase {', '.join(errors)}")
    phases = tuple(PhaseReading(f32(b, VOLTAGE), f32(b, CURRENT), f32(b, POWER), f32(b, APPARENT),
                                f32(b, POWER_FACTOR)) for b in phase_blocks)
    if not plausible_voltages([p.voltage_v for p in phases]):
        raise InvalidReading("phase voltages out of range: "
                             + ", ".join(f"{n} {p.voltage_v:g} V" for n, p in zip(PHASE_NAMES, phases)))
    for name, phase in zip(PHASE_NAMES, phases):
        _check_value(f"phase {name} current", phase.current_a, MAX_CURRENT_A)
        _check_value(f"phase {name} active power", phase.power_w, MAX_POWER_W)
        _check_value(f"phase {name} apparent power", phase.apparent_va, MAX_POWER_W)
        _check_value(f"phase {name} power factor", phase.power_factor, MAX_ABS_POWER_FACTOR)
    reading = ShellyReading(
        timestamp=registers_to_uint32(head[TIMESTAMP], head[TIMESTAMP + 1], low_word_first=low_word_first),
        total_current_a=f32(head, TOTAL_CURRENT),
        total_power_w=f32(head, TOTAL_POWER),
        total_apparent_va=f32(head, TOTAL_APPARENT),
        phases=phases,
        warnings=tuple(text for offset, text in ((NEUTRAL_ERROR, "neutral meter error"),
                                                 (PHASE_SEQUENCE_ERROR, "phase sequence error"))
                       if head[offset]),
    )
    _check_value("total current", reading.total_current_a, 3 * MAX_CURRENT_A)
    _check_value("total active power", reading.total_power_w, 3 * MAX_POWER_W)
    _check_value("total apparent power", reading.total_apparent_va, 3 * MAX_POWER_W)
    return reading


def _check_value(name, value, limit):
    if not math.isfinite(value) or abs(value) > limit:
        raise InvalidReading(f"{name} {value!r} is not plausible")


# ---------------------------------------------------------------- Modbus TCP client

class ShellyModbusClient:
    """Reads a Shelly Pro 3EM over Modbus TCP: one connection, kept open between polls,
    one request in flight at a time. Any protocol error closes the connection; the next
    read() opens a new one."""

    def __init__(self, host: str, port: int, *, unit_id: int = 1, timeout_s: float = 1.0):
        if not is_allowed_meter_ip(host):
            raise ValueError(f"{host!r} is not an IP address on a private network or loopback")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError(f"invalid port {port!r}")
        if isinstance(unit_id, bool) or not isinstance(unit_id, int) or not 0 <= unit_id <= 255:
            raise ValueError(f"invalid unit id {unit_id!r}")
        if not timeout_s > 0:
            raise ValueError("timeout_s must be positive")
        self.host, self.port, self.unit_id, self.timeout_s = host, port, unit_id, timeout_s
        self._address = ipaddress.ip_address(host)
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._transaction = 0
        self.base: int | None = None                # register base, once a reading succeeded
        self.low_word_first: bool | None = None     # float word order, once decided
        self._unit_warned = False

    @classmethod
    def from_config(cls, cfg: SiteConfig, port: int | None = None) -> "ShellyModbusClient":
        return cls(cfg.shelly_ip, cfg.ct_meter_port if port is None else port,
                   unit_id=cfg.shelly_unit_id, timeout_s=cfg.ct_timeout_s)

    @property
    def connected(self) -> bool:
        return self._writer is not None

    async def read(self) -> ShellyReading:
        """One complete, checked reading, within timeout_s (connecting included).
        Raises ModbusError (InvalidReading for values that cannot be trusted)."""
        try:
            async with asyncio.timeout(self.timeout_s):
                return await self._read()
        except (InvalidReading, ModbusExceptionResponse):
            raise                           # the link itself is fine: keep the connection
        except ModbusError:
            await self.close()
            raise
        except TimeoutError:
            await self.close()
            raise ModbusError(f"no answer within {self.timeout_s:g} s") from None
        except EOFError:
            await self.close()
            raise ModbusError("the meter closed the connection") from None
        except OSError as error:
            await self.close()
            raise ModbusError(f"connection failed: {error or type(error).__name__}") from None

    async def close(self):
        writer, self._reader, self._writer = self._writer, None, None
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, asyncio.CancelledError):
                pass

    async def _connect(self):
        reader, writer = await asyncio.open_connection(self.host, self.port)
        peer = writer.get_extra_info("peername")
        try:
            peer_ok = bool(peer) and ipaddress.ip_address(str(peer[0]).split("%")[0]) == \
                ipaddress.ip_address(self.host.split("%")[0])
        except ValueError:
            peer_ok = False
        if not peer_ok:
            writer.close()
            raise ModbusError(f"connected peer {peer!r} is not the configured meter {self.host}")
        self._reader, self._writer = reader, writer

    async def _read(self) -> ShellyReading:
        if self._writer is None:
            await self._connect()
        bases = (self.base,) if self.base is not None else (DOCUMENTED_BASE, ALTERNATE_BASE)
        for base in bases:
            try:
                head = await self.read_input_registers(base + HEAD_BLOCK[0], HEAD_BLOCK[1])
                break
            except ModbusExceptionResponse as error:
                if error.code != ILLEGAL_DATA_ADDRESS or base == bases[-1]:
                    raise
        phase_blocks = [await self.read_input_registers(base + offset, count) for offset, count in PHASE_BLOCKS]
        low_word_first = self.low_word_first
        if low_word_first is None:
            low_word_first = detect_word_order(phase_blocks)
        reading = decode_reading(head, phase_blocks,
                                 low_word_first=DEFAULT_LOW_WORD_FIRST if low_word_first is None else low_word_first)
        if self.base is None:
            self.base = base
        self.low_word_first = low_word_first
        return reading

    async def read_input_registers(self, address: int, count: int) -> list[int]:
        """Function code 4 on the open connection. Raises ModbusExceptionResponse if the
        meter refuses, ModbusError if the answer does not match the request."""
        if not 1 <= count <= MAX_REGISTERS_PER_READ or not 0 <= address <= 0x10000 - count:
            raise ValueError(f"cannot read {count} registers at {address}")
        if self._writer is None:
            raise ModbusError("not connected")
        self._transaction = (self._transaction + 1) & 0xFFFF
        transaction = self._transaction
        self._writer.write(MBAP.pack(transaction, 0, 6, self.unit_id)
                           + struct.pack(">BHH", READ_INPUT_REGISTERS, address, count))
        await self._writer.drain()
        answer, protocol, length, unit = MBAP.unpack(await self._reader.readexactly(MBAP.size))
        if protocol != 0:
            raise ModbusError(f"protocol id {protocol} in the reply (Modbus is 0)")
        if not 3 <= length <= MAX_PDU_BYTES + 1:
            raise ModbusError(f"invalid length {length} in the reply")
        pdu = await self._reader.readexactly(length - 1)
        if answer != transaction:
            raise ModbusError(f"reply to transaction {answer}, expected {transaction}")
        if unit != self.unit_id and not self._unit_warned:
            log.warning("%s answers as unit %d, not the configured unit %d (ct_meter.unit_id); "
                        "readings are still used", MODEL, unit, self.unit_id)
            self._unit_warned = True
        function = pdu[0]
        if function == READ_INPUT_REGISTERS | EXCEPTION_BIT:
            if len(pdu) != 2:
                raise ModbusError("malformed exception reply")
            raise ModbusExceptionResponse(READ_INPUT_REGISTERS, pdu[1])
        if function != READ_INPUT_REGISTERS:
            raise ModbusError(f"reply has function {function:#04x}, expected {READ_INPUT_REGISTERS:#04x}")
        if len(pdu) != 2 + 2 * count or pdu[1] != 2 * count:
            raise ModbusError(f"reply has {len(pdu) - 2} data bytes, expected {2 * count}")
        return list(struct.unpack(f">{count}H", pdu[2:]))


# ---------------------------------------------------------------- status for the dashboard

class CtMeterMonitor:
    """The Shelly's polling state: last reading, latency, counters, errors. Logs once per
    change of state (failing / restored), not once per poll."""

    def __init__(self, cfg: SiteConfig, *, monotonic=time.monotonic):
        self.cfg, self._monotonic = cfg, monotonic
        self.reading: ShellyReading | None = None
        self.received_at: float | None = None
        self.latency_ms: float | None = None
        self._latencies = deque(maxlen=LATENCIES_KEPT)
        self.polls_ok = self.polls_failed = self.consecutive_failures = 0
        self.last_error: str | None = None
        self.register_base: int | None = None
        self.low_word_first: bool | None = None
        self._failing = False
        self._warned: tuple[str, ...] = ()

    def record_reading(self, reading: ShellyReading, latency_s: float, *, base=None, low_word_first=None):
        first = self.reading is None
        self.reading, self.received_at = reading, self._monotonic()
        self.latency_ms = max(0.0, latency_s) * 1000.0
        self._latencies.append(self.latency_ms)
        self.polls_ok += 1
        if base is not None:
            self.register_base = base
        if low_word_first is not None:
            self.low_word_first = low_word_first
        if first:
            log.info("Modbus TCP: first reading from %s (registers at %s, float32 %s), %.1f ms",
                     self.cfg.ct_meter_label, self.register_base if self.register_base is not None else "?",
                     self.word_order_label, self.latency_ms)
        elif self._failing:
            log.info("Modbus TCP: readings from %s restored after %d failed poll(s)",
                     self.cfg.ct_meter_label, self.consecutive_failures)
        self._failing, self.consecutive_failures = False, 0
        if reading.warnings != self._warned:
            if reading.warnings:
                log.warning("%s reports: %s (the power reading is still used)",
                            self.cfg.ct_meter_label, ", ".join(reading.warnings))
            self._warned = reading.warnings

    def record_failure(self, error: BaseException):
        self.polls_failed += 1
        self.consecutive_failures += 1
        self.last_error = str(error) or type(error).__name__
        if not self._failing:
            log.warning("Modbus TCP: cannot read %s: %s. Retrying every %g s; the EV budget drops "
                        "to the %.1f kW safe floor once the last reading is %g s old",
                        self.cfg.ct_meter_label, self.last_error, self.cfg.ct_poll_interval_s,
                        self.cfg.stale_floor_kw, self.cfg.ct_stale_after_s)
            self._failing = True

    @property
    def word_order_label(self) -> str:
        if self.low_word_first is None:
            return "word order not yet known"
        return "low word first" if self.low_word_first else "high word first"

    def snapshot(self) -> dict:
        cfg, reading = self.cfg, self.reading
        age = None if self.received_at is None else self._monotonic() - self.received_at
        stale = age is None or age > cfg.ct_stale_after_s
        result = {
            "enabled": True,
            "source": cfg.ct_source,
            "model": MODEL,
            "transport": "Modbus TCP",
            "ip": cfg.shelly_ip,
            "port": cfg.ct_meter_port,
            "unit_id": cfg.shelly_unit_id,
            "simulated": is_loopback_host(cfg.shelly_ip),
            "poll_interval_s": cfg.ct_poll_interval_s,
            "stale_after_s": cfg.ct_stale_after_s,
            "scale_factor": cfg.ct_scale_factor,
            "state": "waiting" if reading is None and not self.polls_failed else "stale" if stale else "ok",
            "age_s": _round(age, 2),
            "latency_ms": _round(self.latency_ms, 1),
            "latency_avg_ms": _round(sum(self._latencies) / len(self._latencies), 1) if self._latencies else None,
            "polls_ok": self.polls_ok,
            "polls_failed": self.polls_failed,
            "consecutive_failures": self.consecutive_failures,
            "last_error": self.last_error,
            "register_base": self.register_base,
            "word_order": self.word_order_label,
            "total": None,
            "phases": [],
            "warnings": list(reading.warnings) if reading is not None else [],
            "meter_time": None,
        }
        if reading is not None:
            result["total"] = {"power_kw": _round(reading.total_power_w / 1000.0, 3),
                               "building_kw": _round(reading.total_power_w / 1000.0 * cfg.ct_scale_factor, 3),
                               "current_a": _round(reading.total_current_a, 2),
                               "apparent_kva": _round(reading.total_apparent_va / 1000.0, 3)}
            result["phases"] = [{"name": name, "voltage_v": _round(p.voltage_v, 1),
                                 "current_a": _round(p.current_a, 2), "power_kw": _round(p.power_w / 1000.0, 3),
                                 "power_factor": _round(p.power_factor, 3)}
                                for name, p in zip(PHASE_NAMES, reading.phases)]
            if 0 < reading.timestamp < 2 ** 31:
                result["meter_time"] = datetime.fromtimestamp(reading.timestamp, timezone.utc) \
                    .isoformat(timespec="seconds").replace("+00:00", "Z")
        return result


def _round(value, digits):
    return None if value is None or not math.isfinite(value) else round(value, digits)


# ---------------------------------------------------------------- polling loop

async def ct_meter_poller(cs, client: ShellyModbusClient):
    """Polls the meter every ct_meter.poll_interval_s, forever, and hands each reading
    (or failure) to the CentralSystem. Never stops on an error: a meter that comes back is
    used again at once."""
    cfg = cs.cfg
    loop = asyncio.get_running_loop()
    try:
        while True:
            started = loop.time()
            try:
                reading = await client.read()
            except ModbusError as error:
                cs.record_ct_meter_failure(error)
            except Exception as error:      # a bug must never stop the meter being polled
                log.exception("unexpected error polling %s", cfg.ct_meter_label)
                cs.record_ct_meter_failure(error)
            else:
                cs.record_ct_meter_reading(reading, loop.time() - started, base=client.base,
                                           low_word_first=client.low_word_first)
            await asyncio.sleep(max(0.0, cfg.ct_poll_interval_s - (loop.time() - started)))
    finally:
        await client.close()
