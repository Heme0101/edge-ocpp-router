"""Site configuration. Every site-specific number lives in site_config.json, not in code.

The file is validated strictly when it is loaded: a missing key, an unknown key (usually a
typo), a wrong type or an out-of-range value stops the server at startup with a clear
message, instead of running a building on a silently wrong number.
"""
from __future__ import annotations

import ipaddress
import json
import math
import re
import zlib
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
DEFAULT_CONFIG_PATH = CONFIG_DIR / "site_config.json"
DEMO_CONFIG_PATH = CONFIG_DIR / "site_config.demo.json"

_SCHEMA = {
    "site": {"panel_limit_kw", "safety_margin_kw", "site_meter_id", "timezone"},
    "electrical_service": {"voltage_v", "phases", "main_breaker_a", "breaker_100_percent_rated",
                           "transformer_kva", "min_power_factor"},
    "chargers": {"voltage_v", "max_current_a", "max_charger_kw", "min_charger_kw", "min_increase_w",
                 "taper_threshold_w", "taper_grace_s", "offline_session_timeout_s"},
    "telemetry": {"stale_after_s", "stale_floor_kw", "ct_accuracy_pct"},
    "tariff": {"peak_windows", "peak_budget_cap_kw"},
    "grid_signal": {"enabled", "poll_interval_s", "max_age_s"},
    "pricing": {"mode", "caiso_node", "live_fetch", "poll_interval_s", "max_age_s",
                "boost_below_usd_per_mwh", "throttle_above_usd_per_mwh"},
    "ct_meter": {"source", "shelly_ip", "port", "unit_id", "poll_interval_s", "timeout_s", "stale_after_s",
                 "scale_factor"},
    "server": {"host", "port", "dashboard_port", "allocation_interval_s", "profile_refresh_s",
               "call_timeout_s", "meter_sample_interval_s", "session_log_path", "credentials_path",
               "tls_cert_path", "tls_key_path"},
}
# Optional keys: either all of a group are present, or none of them.
_OPTIONAL = {
    "tariff": {"peak_demand_rate_per_kw", "peak_energy_rate_per_kwh", "offpeak_energy_rate_per_kwh"},
}
# Optional keys that stand alone.
_OPTIONAL_SINGLE = {
    "chargers": {"phase_pairs"},
}
# Sanity bounds that catch unit mistakes (cents typed as dollars). PG&E commercial
# demand charges are tens of $/kW-month and energy rates tens of cents per kWh.
MAX_DEMAND_RATE_PER_KW = 200.0
MAX_ENERGY_RATE_PER_KWH = 5.0
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
J1772_MIN_CURRENT_A = 6.0       # SAE J1772: the lowest pilot current a charger may offer
STANDARD_BREAKER_CONTINUOUS = 0.8   # NEC: a standard breaker carries 80 % continuously
# pricing.mode: what caps the EV budget when no live grid signal does.
PRICING_MODES = ("pge_tou", "caiso_lmp")   # PG&E peak windows, or the CAISO wholesale price
# Plausible wholesale prices in $/MWh. CAISO's bid floor is -$150 and FERC's hard offer cap
# $2,000; anything far outside is a unit mistake or garbled data.
MIN_PRICE_USD_PER_MWH, MAX_PRICE_USD_PER_MWH = -2000.0, 5000.0
MIN_CAISO_POLL_S = 30.0             # CAISO OASIS refuses clients that query too often
_CAISO_NODE = re.compile(r"[A-Za-z0-9_\-]{1,64}")
# ct_meter.source: where the main-feeder CT reading comes from. "ocpp": a site meter that
# connects as a charge point and sends MeterValues; "shelly_modbus": a Shelly Pro 3EM
# polled over Modbus TCP (see shelly_modbus.py).
CT_SOURCES = ("ocpp", "shelly_modbus")
MODBUS_TCP_PORT = 502               # the standard port, used by the physical meter
SHELLY_SIM_PORT = 5020              # the local simulator: above 1023, so no root needed
MIN_CT_POLL_S = 0.1
MAX_CT_STALE_S = 60.0
# ct_meter.scale_factor: the Shelly's CT clamps sit on one part of the building, not on
# the utility feed, so their reading is multiplied by this to give the whole building's
# load (the EV chargers are not on the clamped circuits). 300: a commercial building
# about 300 times the clamped circuits.
MAX_CT_SCALE_FACTOR = 10_000.0
# Phase-pair balancing. On a 3-phase service, a charger at the line-to-line voltage (e.g.
# 208 V on 208Y/120) is wired across two of the three conductors and draws the same
# current on both. Breakers trip per conductor, so each one is held to its own limit.
PHASES = ("L1", "L2", "L3")
PHASE_PAIRS = {"L1-L2": ("L1", "L2"), "L2-L3": ("L2", "L3"), "L3-L1": ("L3", "L1")}
PHASE_PAIR_ROTATION = ("L1-L2", "L2-L3", "L3-L1")   # the usual installer rotation
_TRAILING_NUMBER = re.compile(r"(\d+)$")


class ConfigError(ValueError):
    """site_config.json is missing, malformed, or has a value out of range."""


@dataclass(frozen=True)
class PeakWindow:
    """A daily window in site-local time. start is inclusive, end is exclusive.

    An end earlier than the start means the window runs past midnight (e.g. 22:00-02:00).
    """
    start_minute: int
    end_minute: int

    def contains(self, minute_of_day: int) -> bool:
        if self.start_minute < self.end_minute:
            return self.start_minute <= minute_of_day < self.end_minute
        return minute_of_day >= self.start_minute or minute_of_day < self.end_minute


@dataclass(frozen=True)
class SiteConfig:
    panel_limit_kw: float
    safety_margin_kw: float
    site_meter_id: str
    timezone: str
    service_voltage_v: float
    service_phases: int
    main_breaker_a: float
    breaker_100_percent_rated: bool
    transformer_kva: float
    min_power_factor: float
    charger_voltage_v: float
    charger_max_current_a: float
    max_charger_kw: float
    min_charger_kw: float
    min_increase_w: float
    taper_threshold_w: float
    taper_grace_s: float
    offline_session_timeout_s: float
    telemetry_stale_after_s: float
    stale_floor_kw: float
    ct_accuracy_pct: float
    peak_windows: tuple[PeakWindow, ...]
    peak_budget_cap_kw: float
    grid_signal_enabled: bool
    grid_signal_poll_interval_s: float
    grid_signal_max_age_s: float
    host: str
    port: int
    allocation_interval_s: float
    profile_refresh_s: float
    call_timeout_s: float
    meter_sample_interval_s: int
    session_log_path: str | None
    dashboard_port: int
    # Charger and site-meter passwords (see auth.py). None turns authentication off, which
    # is allowed only while the server listens on loopback.
    credentials_path: str | None
    # TLS certificate and private key (PEM) for wss:// and https:// (see tls.py). Both or
    # neither; required unless the server listens on loopback only.
    tls_cert_path: str | None
    tls_key_path: str | None
    # What caps the EV budget when no live grid signal does (see pricing.py): the PG&E
    # peak windows ("pge_tou") or the CAISO real-time wholesale price ("caiso_lmp").
    pricing_mode: str
    caiso_node: str                     # CAISO pricing node, e.g. TH_NP15_GEN-APND
    caiso_live_fetch: bool              # False: never go online; use the built-in schedule
    caiso_poll_interval_s: float
    caiso_max_age_s: float              # an older live price is replaced by the schedule
    price_boost_below_usd_per_mwh: float      # at or below: no price cap (charge as fast as allowed)
    price_throttle_above_usd_per_mwh: float   # at or above: tariff.peak_budget_cap_kw
    # The main-feeder CT (see CT_SOURCES). For a Shelly Pro 3EM: its address (an IP
    # literal on a private network or loopback), Modbus TCP port (None: 5020 on loopback,
    # where the simulator runs, otherwise the standard 502) and unit id, how often it is
    # polled, how long one poll may take, and how old its last reading may get before
    # the EV budget drops to the safe floor (NEC 625.42 safe-throttle).
    ct_source: str
    shelly_ip: str
    shelly_port: int | None
    shelly_unit_id: int
    ct_poll_interval_s: float
    ct_timeout_s: float
    ct_meter_stale_after_s: float
    # Shelly only: reading x ct_scale_factor = the building's load, EVs excluded (see
    # MAX_CT_SCALE_FACTOR). Not used for the OCPP site meter, which measures the whole site.
    ct_scale_factor: float
    # Tariff rates for the savings estimate (None: savings are reported in kW/kWh only).
    peak_demand_rate_per_kw: float | None = None       # $ per kW of monthly peak-window demand
    peak_energy_rate_per_kwh: float | None = None      # $ per kWh inside a peak window
    offpeak_energy_rate_per_kwh: float | None = None   # $ per kWh outside the peak windows
    # chargers.phase_pairs: ((charger_id, "L1-L2" | "L2-L3" | "L3-L1"), ...), sorted by id.
    # A charger not listed gets an assumed pair (see phase_pair_for). Only allowed where
    # phase balancing applies (see phase_balancing).
    charger_phase_pairs: tuple = ()

    def __post_init__(self):
        # Runs on every construction, including dataclasses.replace(), so a config can
        # never exist in an invalid state.
        _check("site.panel_limit_kw", self.panel_limit_kw, low=0.0, low_inclusive=False)
        _check("site.safety_margin_kw", self.safety_margin_kw, low=0.0)
        if self.safety_margin_kw >= self.panel_limit_kw:
            raise ConfigError("site.safety_margin_kw must be smaller than site.panel_limit_kw")
        usable_kw = self.panel_limit_kw - self.safety_margin_kw
        _check_text("site.site_meter_id", self.site_meter_id)
        if "/" in self.site_meter_id:
            raise ConfigError("site.site_meter_id must not contain '/'")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise ConfigError(f"site.timezone {self.timezone!r} is not a known IANA time zone")
        self._check_electrical()
        _check("chargers.max_charger_kw", self.max_charger_kw, low=0.0, low_inclusive=False)
        _check("chargers.min_charger_kw", self.min_charger_kw, low=0.0, low_inclusive=False,
               high=self.max_charger_kw)
        # Increases smaller than this are not sent (decreases always are). It must stay
        # below the minimum, or a stopped car could never be started.
        _check("chargers.min_increase_w", self.min_increase_w, low=0.0,
               high=self.min_charger_kw * 1000.0, high_inclusive=False)
        # A threshold at or above the minimum would make every car at the minimum look idle.
        _check("chargers.taper_threshold_w", self.taper_threshold_w, low=0.0,
               high=self.min_charger_kw * 1000.0, high_inclusive=False)
        _check("chargers.taper_grace_s", self.taper_grace_s, low=0.0)
        _check("chargers.offline_session_timeout_s", self.offline_session_timeout_s,
               low=0.0, low_inclusive=False)
        _check("telemetry.stale_after_s", self.telemetry_stale_after_s, low=0.0, low_inclusive=False)
        # Below the minimum nobody could charge on stale data, which is exactly the 0 W
        # case the floor exists to avoid.
        _check("telemetry.stale_floor_kw", self.stale_floor_kw, low=self.min_charger_kw,
               high=usable_kw)
        # A meter accuracy class: 0.2, 0.5, 1 or 2 % are usual for CT meters.
        _check("telemetry.ct_accuracy_pct", self.ct_accuracy_pct, low=0.0, high=5.0)
        if self.ct_tolerance_kw > self.safety_margin_kw:
            raise ConfigError("site.safety_margin_kw must at least cover the CT meter's accuracy "
                              f"({self.ct_tolerance_kw:g} kW)")
        if not isinstance(self.peak_windows, tuple) or not all(
                isinstance(w, PeakWindow) for w in self.peak_windows):
            raise ConfigError("tariff.peak_windows must be a list of windows")
        _check("tariff.peak_budget_cap_kw", self.peak_budget_cap_kw, low=0.0)
        if not isinstance(self.grid_signal_enabled, bool):
            raise ConfigError("grid_signal.enabled must be true or false")
        _check("grid_signal.poll_interval_s", self.grid_signal_poll_interval_s, low=0.0,
               low_inclusive=False)
        _check("grid_signal.max_age_s", self.grid_signal_max_age_s, low=0.0, low_inclusive=False)
        _check_text("server.host", self.host)
        if isinstance(self.port, bool) or not isinstance(self.port, int) or not 0 <= self.port <= 65535:
            raise ConfigError("server.port must be a whole number from 0 to 65535")
        _check("server.allocation_interval_s", self.allocation_interval_s, low=0.0, low_inclusive=False)
        _check("server.profile_refresh_s", self.profile_refresh_s, low=0.0, low_inclusive=False)
        _check("server.call_timeout_s", self.call_timeout_s, low=0.0, low_inclusive=False)
        if isinstance(self.meter_sample_interval_s, bool) or not isinstance(self.meter_sample_interval_s, int) \
                or not 1 <= self.meter_sample_interval_s < self.telemetry_stale_after_s:
            # OCPP's MeterValueSampleInterval is whole seconds; readings must arrive well
            # before they would count as stale.
            raise ConfigError("server.meter_sample_interval_s must be a whole number of seconds, "
                              "at least 1 and below telemetry.stale_after_s")
        if self.session_log_path is not None:
            _check_text("server.session_log_path", self.session_log_path)
        if isinstance(self.dashboard_port, bool) or not isinstance(self.dashboard_port, int) \
                or not 0 <= self.dashboard_port <= 65535:
            raise ConfigError("server.dashboard_port must be a whole number from 0 to 65535")
        if self.dashboard_port != 0 and self.dashboard_port == self.port:
            raise ConfigError("server.dashboard_port must differ from server.port")
        if self.credentials_path is not None:
            _check_text("server.credentials_path", self.credentials_path)
        elif not is_loopback_host(self.host):
            raise ConfigError("server.credentials_path is required when server.host is not a loopback "
                              "address: without it, anything on the network could connect as a "
                              "charger or as the site meter")
        if (self.tls_cert_path is None) != (self.tls_key_path is None):
            raise ConfigError("server.tls_cert_path and server.tls_key_path: give both, or neither")
        if self.tls_cert_path is not None:
            _check_text("server.tls_cert_path", self.tls_cert_path)
            _check_text("server.tls_key_path", self.tls_key_path)
        elif not is_loopback_host(self.host):
            raise ConfigError("server.tls_cert_path and server.tls_key_path are required when server.host "
                              "is not a loopback address: without TLS, charger passwords and site data "
                              "cross the network in plain text")
        self._check_rates()
        self._check_pricing()
        self._check_ct_meter()
        self._check_phase_pairs()

    def _check_phase_pairs(self):
        pairs = self.charger_phase_pairs
        if not isinstance(pairs, tuple) or not all(
                isinstance(item, tuple) and len(item) == 2 for item in pairs):
            raise ConfigError("chargers.phase_pairs must map charger ids to phase pairs")
        ids = [charger_id for charger_id, _ in pairs]
        if len(set(ids)) != len(ids):
            raise ConfigError("chargers.phase_pairs lists a charger more than once")
        for charger_id, pair in pairs:
            _check_text("chargers.phase_pairs charger id", charger_id)
            if charger_id == self.site_meter_id:
                raise ConfigError(f"chargers.phase_pairs: {charger_id!r} is the site meter, not a charger")
            if pair not in PHASE_PAIRS:
                raise ConfigError(f"chargers.phase_pairs[{charger_id!r}] must be one of "
                                  f"{', '.join(PHASE_PAIR_ROTATION)} (or null), got {pair!r}")
        if pairs and not self.phase_balancing:
            raise ConfigError(
                "chargers.phase_pairs only applies when the chargers are wired line-to-line on a "
                "3-phase service (chargers.voltage_v equal to electrical_service.voltage_v, e.g. "
                f"208 V on 208Y/120); this site has {self.charger_voltage_v:g} V chargers on a "
                f"{self.service_voltage_v:g} V {self.service_phases}-phase service")

    @property
    def phase_balancing(self) -> bool:
        """True when every charger sits across two of the service's three conductors
        (3-phase service, chargers at its line-to-line voltage, e.g. 208 V on 208Y/120),
        so each conductor is held to max_phase_current_a. False otherwise, e.g. 208 V
        chargers behind a step-down transformer on a 480 V service: their conductors are
        not the ones the CT and the main breaker see, so only the total kW is managed."""
        return self.service_phases == 3 and math.isclose(self.charger_voltage_v, self.service_voltage_v,
                                                         rel_tol=0.01)

    @property
    def max_phase_current_a(self) -> float:
        """The most each conductor (L1, L2, L3) may carry continuously: the main breaker's
        continuous rating (80 % of its trip rating: the NEC's 125 % rule for continuous loads
        such as EV charging, 210.20(A), 215.3 and 230.42(A); 100 % if the breaker is
        100 %-rated), or the
        transformer's full-load current if that is lower."""
        breaker_share = 1.0 if self.breaker_100_percent_rated else STANDARD_BREAKER_CONTINUOUS
        breaker_a = self.main_breaker_a * breaker_share
        phase_factor = math.sqrt(3) if self.service_phases == 3 else 1.0
        transformer_a = self.transformer_kva * 1000 / (self.service_voltage_v * phase_factor)
        return min(breaker_a, transformer_a)

    def phase_pair_configured(self, charger_id: str) -> bool:
        return any(charger_id == cid for cid, _ in self.charger_phase_pairs)

    def phase_pair_for(self, charger_id: str) -> str:
        """The conductors a charger is wired across: chargers.phase_pairs, or, for a
        charger not listed there, an ASSUMED pair from the usual installer rotation by the
        number at the end of its id (CP_1 -> L1-L2, CP_2 -> L2-L3, CP_3 -> L3-L1, CP_4 ->
        L1-L2, ...; an id without a number gets a fixed pair from a checksum of the id).
        Fixed for a given id, so it never changes with connection order or a restart."""
        for cid, pair in self.charger_phase_pairs:
            if cid == charger_id:
                return pair
        match = _TRAILING_NUMBER.search(charger_id)
        index = int(match.group(1)) - 1 if match else zlib.crc32(charger_id.encode("utf-8"))
        return PHASE_PAIR_ROTATION[index % len(PHASE_PAIR_ROTATION)]

    def _check_ct_meter(self):
        if self.ct_source not in CT_SOURCES:
            raise ConfigError(f"ct_meter.source must be one of {', '.join(CT_SOURCES)}, got {self.ct_source!r}")
        if not is_allowed_meter_ip(self.shelly_ip):
            raise ConfigError("ct_meter.shelly_ip must be an IP address on a private network or loopback "
                              f"(e.g. 192.168.33.2 or 127.0.0.1), got {self.shelly_ip!r}: Modbus TCP has no "
                              "authentication or encryption, so the meter must never be reached across the "
                              "internet, and a host name would let DNS decide which device is trusted")
        if self.shelly_port is not None and (isinstance(self.shelly_port, bool) or not isinstance(
                self.shelly_port, int) or not 1 <= self.shelly_port <= 65535):
            raise ConfigError("ct_meter.port must be a whole number from 1 to 65535, or null "
                              f"(automatic: {SHELLY_SIM_PORT} on loopback, {MODBUS_TCP_PORT} otherwise)")
        if isinstance(self.shelly_unit_id, bool) or not isinstance(self.shelly_unit_id, int) \
                or not 0 <= self.shelly_unit_id <= 255:
            raise ConfigError("ct_meter.unit_id must be a whole number from 0 to 255")
        _check("ct_meter.stale_after_s", self.ct_meter_stale_after_s, low=0.0, low_inclusive=False,
               high=MAX_CT_STALE_S)
        # A reading must have the chance to arrive, several times, before it counts as stale.
        _check("ct_meter.poll_interval_s", self.ct_poll_interval_s, low=MIN_CT_POLL_S,
               high=self.ct_meter_stale_after_s, high_inclusive=False)
        _check("ct_meter.scale_factor", self.ct_scale_factor, low=0.0, low_inclusive=False,
               high=MAX_CT_SCALE_FACTOR)
        _check("ct_meter.timeout_s", self.ct_timeout_s, low=0.0, low_inclusive=False,
               high=self.ct_meter_stale_after_s, high_inclusive=False)

    @property
    def ct_meter_port(self) -> int:
        """The Shelly's Modbus TCP port: as configured, or 5020 on loopback (the local
        simulator) and 502 (the standard port) anywhere else. So moving from the simulator
        to the physical meter takes only a new shelly_ip."""
        if self.shelly_port is not None:
            return self.shelly_port
        return SHELLY_SIM_PORT if is_loopback_host(self.shelly_ip) else MODBUS_TCP_PORT

    @property
    def ct_stale_after_s(self) -> float:
        """How old the main-feeder CT reading may be before the safe floor applies."""
        return self.ct_meter_stale_after_s if self.ct_source == "shelly_modbus" else self.telemetry_stale_after_s

    @property
    def ct_measures_evs(self) -> bool:
        """True: the CT reading is the whole site, EV chargers included (the OCPP site
        meter on the main feeder). False: it is the building only, scaled by
        ct_scale_factor (the Shelly Pro 3EM, clamped on part of the building)."""
        return self.ct_source == "ocpp"

    @property
    def ct_meter_label(self) -> str:
        """Names the CT meter in log messages."""
        if self.ct_source != "shelly_modbus":
            return self.site_meter_id
        host = f"[{self.shelly_ip}]" if ":" in self.shelly_ip else self.shelly_ip
        return f"the Shelly Pro 3EM at {host}:{self.ct_meter_port}"

    def _check_pricing(self):
        if self.pricing_mode not in PRICING_MODES:
            raise ConfigError(f"pricing.mode must be one of {', '.join(PRICING_MODES)}, "
                              f"got {self.pricing_mode!r}")
        if not isinstance(self.caiso_node, str) or not _CAISO_NODE.fullmatch(self.caiso_node):
            raise ConfigError("pricing.caiso_node must be a CAISO node name (letters, digits, '_' "
                              f"and '-'), got {self.caiso_node!r}")
        if not isinstance(self.caiso_live_fetch, bool):
            raise ConfigError("pricing.live_fetch must be true or false")
        _check("pricing.poll_interval_s", self.caiso_poll_interval_s, low=MIN_CAISO_POLL_S)
        # A live price must outlive the gap between two polls, or it would never be used.
        _check("pricing.max_age_s", self.caiso_max_age_s, low=self.caiso_poll_interval_s,
               low_inclusive=False)
        _check("pricing.boost_below_usd_per_mwh", self.price_boost_below_usd_per_mwh,
               low=MIN_PRICE_USD_PER_MWH, high=MAX_PRICE_USD_PER_MWH)
        _check("pricing.throttle_above_usd_per_mwh", self.price_throttle_above_usd_per_mwh,
               low=self.price_boost_below_usd_per_mwh, low_inclusive=False, high=MAX_PRICE_USD_PER_MWH)

    @property
    def tls_enabled(self) -> bool:
        return self.tls_cert_path is not None

    def _check_rates(self):
        rates = (self.peak_demand_rate_per_kw, self.peak_energy_rate_per_kwh,
                 self.offpeak_energy_rate_per_kwh)
        if all(rate is None for rate in rates):
            return
        if any(rate is None for rate in rates):
            raise ConfigError("tariff: give all three of peak_demand_rate_per_kw, "
                              "peak_energy_rate_per_kwh and offpeak_energy_rate_per_kwh, or none")
        _check("tariff.peak_demand_rate_per_kw", self.peak_demand_rate_per_kw, low=0.0,
               high=MAX_DEMAND_RATE_PER_KW)
        _check("tariff.peak_energy_rate_per_kwh", self.peak_energy_rate_per_kwh, low=0.0,
               high=MAX_ENERGY_RATE_PER_KWH)
        _check("tariff.offpeak_energy_rate_per_kwh", self.offpeak_energy_rate_per_kwh, low=0.0,
               high=MAX_ENERGY_RATE_PER_KWH)
        if self.offpeak_energy_rate_per_kwh > self.peak_energy_rate_per_kwh:
            raise ConfigError("tariff.offpeak_energy_rate_per_kwh must not exceed "
                              "tariff.peak_energy_rate_per_kwh")

    @property
    def savings_enabled(self) -> bool:
        return self.peak_demand_rate_per_kw is not None

    def _check_electrical(self):
        """The kW settings must be physically possible for the installed equipment."""
        _check("electrical_service.voltage_v", self.service_voltage_v, low=0.0, low_inclusive=False)
        if self.service_phases not in (1, 3) or isinstance(self.service_phases, bool):
            raise ConfigError("electrical_service.phases must be 1 or 3")
        _check("electrical_service.main_breaker_a", self.main_breaker_a, low=0.0, low_inclusive=False)
        if not isinstance(self.breaker_100_percent_rated, bool):
            raise ConfigError("electrical_service.breaker_100_percent_rated must be true or false")
        _check("electrical_service.transformer_kva", self.transformer_kva, low=0.0, low_inclusive=False)
        _check("electrical_service.min_power_factor", self.min_power_factor, low=0.0,
               low_inclusive=False, high=1.0)
        capacity_kw = self.continuous_capacity_kw
        if self.panel_limit_kw > capacity_kw + 1e-9:
            raise ConfigError(
                f"site.panel_limit_kw {self.panel_limit_kw} is above what the service can carry "
                f"continuously: {capacity_kw:.1f} kW (the lower of the transformer and "
                f"{'100' if self.breaker_100_percent_rated else '80'} % of the main breaker, at "
                f"power factor {self.min_power_factor}). EV charging is a continuous load.")

        _check("chargers.voltage_v", self.charger_voltage_v, low=0.0, low_inclusive=False)
        _check("chargers.max_current_a", self.charger_max_current_a, low=J1772_MIN_CURRENT_A)
        rated_kw = round(self.charger_voltage_v * self.charger_max_current_a, 6) / 1000
        if self.max_charger_kw > rated_kw:
            raise ConfigError(f"chargers.max_charger_kw {self.max_charger_kw} is above the chargers' "
                              f"rating: {self.charger_max_current_a:g} A x {self.charger_voltage_v:g} V "
                              f"= {rated_kw:g} kW")
        j1772_min_kw = round(self.charger_voltage_v * J1772_MIN_CURRENT_A, 6) / 1000
        if self.min_charger_kw < j1772_min_kw:
            raise ConfigError(f"chargers.min_charger_kw {self.min_charger_kw} is below the SAE J1772 "
                              f"minimum of 6 A x {self.charger_voltage_v:g} V = {j1772_min_kw:g} kW")

    @property
    def ct_tolerance_kw(self) -> float:
        """What the CT meter cannot resolve: its accuracy over the usable capacity."""
        return self.ct_accuracy_pct / 100 * (self.panel_limit_kw - self.safety_margin_kw)

    @property
    def continuous_capacity_kw(self) -> float:
        """The most the service can carry continuously, in kW: the lower of the utility
        transformer and the main breaker's continuous rating (80 % unless 100 %-rated),
        times the worst expected power factor (breakers and transformers are limited by
        current, i.e. kVA, while the CT meter reports real power, kW)."""
        phase_factor = math.sqrt(3) if self.service_phases == 3 else 1.0
        breaker_share = 1.0 if self.breaker_100_percent_rated else STANDARD_BREAKER_CONTINUOUS
        breaker_kva = self.service_voltage_v * self.main_breaker_a * phase_factor * breaker_share / 1000
        return min(self.transformer_kva, breaker_kva) * self.min_power_factor

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def load_site_config(path: str | Path = DEFAULT_CONFIG_PATH) -> SiteConfig:
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}")
    except (OSError, UnicodeDecodeError) as error:
        raise ConfigError(f"cannot read {path}: {error}")
    except json.JSONDecodeError as error:
        raise ConfigError(f"{path} is not valid JSON: {error}")

    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a JSON object")
    _exact_keys("top level", data, set(_SCHEMA))
    for section, keys in _SCHEMA.items():
        if not isinstance(data[section], dict):
            raise ConfigError(f"{section} must be a JSON object")
        optional = _OPTIONAL.get(section, set())
        present = optional & set(data[section])
        if present and present != optional:
            raise ConfigError(f"{section}: give all of {sorted(optional)} or none "
                              f"(missing {sorted(optional - present)})")
        present |= _OPTIONAL_SINGLE.get(section, set()) & set(data[section])
        _exact_keys(section, data[section], keys | present)

    site, chargers, telemetry = data["site"], data["chargers"], data["telemetry"]
    service = data["electrical_service"]
    tariff, grid, server = data["tariff"], data["grid_signal"], data["server"]
    pricing, ct_meter = data["pricing"], data["ct_meter"]

    log_path = _relative_to(path, server["session_log_path"])
    credentials_path = _relative_to(path, server["credentials_path"])
    tls_cert_path = _relative_to(path, server["tls_cert_path"])
    tls_key_path = _relative_to(path, server["tls_key_path"])

    return SiteConfig(
        panel_limit_kw=_num("site.panel_limit_kw", site["panel_limit_kw"]),
        safety_margin_kw=_num("site.safety_margin_kw", site["safety_margin_kw"]),
        site_meter_id=site["site_meter_id"],
        timezone=site["timezone"],
        service_voltage_v=_num("electrical_service.voltage_v", service["voltage_v"]),
        service_phases=service["phases"],
        main_breaker_a=_num("electrical_service.main_breaker_a", service["main_breaker_a"]),
        breaker_100_percent_rated=service["breaker_100_percent_rated"],
        transformer_kva=_num("electrical_service.transformer_kva", service["transformer_kva"]),
        min_power_factor=_num("electrical_service.min_power_factor", service["min_power_factor"]),
        charger_voltage_v=_num("chargers.voltage_v", chargers["voltage_v"]),
        charger_max_current_a=_num("chargers.max_current_a", chargers["max_current_a"]),
        max_charger_kw=_num("chargers.max_charger_kw", chargers["max_charger_kw"]),
        min_charger_kw=_num("chargers.min_charger_kw", chargers["min_charger_kw"]),
        min_increase_w=_num("chargers.min_increase_w", chargers["min_increase_w"]),
        taper_threshold_w=_num("chargers.taper_threshold_w", chargers["taper_threshold_w"]),
        taper_grace_s=_num("chargers.taper_grace_s", chargers["taper_grace_s"]),
        offline_session_timeout_s=_num("chargers.offline_session_timeout_s",
                                       chargers["offline_session_timeout_s"]),
        telemetry_stale_after_s=_num("telemetry.stale_after_s", telemetry["stale_after_s"]),
        stale_floor_kw=_num("telemetry.stale_floor_kw", telemetry["stale_floor_kw"]),
        ct_accuracy_pct=_num("telemetry.ct_accuracy_pct", telemetry["ct_accuracy_pct"]),
        peak_windows=_parse_windows(tariff["peak_windows"]),
        peak_budget_cap_kw=_num("tariff.peak_budget_cap_kw", tariff["peak_budget_cap_kw"]),
        grid_signal_enabled=grid["enabled"],
        grid_signal_poll_interval_s=_num("grid_signal.poll_interval_s", grid["poll_interval_s"]),
        grid_signal_max_age_s=_num("grid_signal.max_age_s", grid["max_age_s"]),
        host=server["host"],
        port=server["port"],
        allocation_interval_s=_num("server.allocation_interval_s", server["allocation_interval_s"]),
        profile_refresh_s=_num("server.profile_refresh_s", server["profile_refresh_s"]),
        call_timeout_s=_num("server.call_timeout_s", server["call_timeout_s"]),
        meter_sample_interval_s=server["meter_sample_interval_s"],
        session_log_path=log_path,
        dashboard_port=server["dashboard_port"],
        credentials_path=credentials_path,
        tls_cert_path=tls_cert_path,
        tls_key_path=tls_key_path,
        pricing_mode=pricing["mode"],
        caiso_node=pricing["caiso_node"],
        caiso_live_fetch=pricing["live_fetch"],
        caiso_poll_interval_s=_num("pricing.poll_interval_s", pricing["poll_interval_s"]),
        caiso_max_age_s=_num("pricing.max_age_s", pricing["max_age_s"]),
        price_boost_below_usd_per_mwh=_num("pricing.boost_below_usd_per_mwh",
                                           pricing["boost_below_usd_per_mwh"]),
        price_throttle_above_usd_per_mwh=_num("pricing.throttle_above_usd_per_mwh",
                                              pricing["throttle_above_usd_per_mwh"]),
        ct_source=ct_meter["source"],
        shelly_ip=ct_meter["shelly_ip"],
        shelly_port=ct_meter["port"],
        shelly_unit_id=ct_meter["unit_id"],
        ct_poll_interval_s=_num("ct_meter.poll_interval_s", ct_meter["poll_interval_s"]),
        ct_timeout_s=_num("ct_meter.timeout_s", ct_meter["timeout_s"]),
        ct_meter_stale_after_s=_num("ct_meter.stale_after_s", ct_meter["stale_after_s"]),
        ct_scale_factor=_num("ct_meter.scale_factor", ct_meter["scale_factor"]),
        peak_demand_rate_per_kw=_optional_num(tariff, "peak_demand_rate_per_kw"),
        peak_energy_rate_per_kwh=_optional_num(tariff, "peak_energy_rate_per_kwh"),
        offpeak_energy_rate_per_kwh=_optional_num(tariff, "offpeak_energy_rate_per_kwh"),
        charger_phase_pairs=_parse_phase_pairs(chargers.get("phase_pairs", {})),
    )


def _parse_phase_pairs(raw):
    """{"CP_1": "L1-L2", "CP_2": null, ...} -> (("CP_1", "L1-L2"),), sorted by id. null
    (or leaving a charger out) means the pair is assumed; SiteConfig checks the rest."""
    if not isinstance(raw, dict):
        raise ConfigError("chargers.phase_pairs must be an object mapping charger ids to "
                          f"{', '.join(PHASE_PAIR_ROTATION)} or null")
    return tuple(sorted((cid, pair) for cid, pair in raw.items() if pair is not None))


def _relative_to(config_path: Path, value):
    """A relative file path in the config is relative to the config file itself."""
    if isinstance(value, str) and value and not Path(value).is_absolute():
        return str(config_path.resolve().parent / value)
    return value


def is_loopback_host(host) -> bool:
    """True if listening on `host` accepts connections from this machine only."""
    if not isinstance(host, str):
        return False
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip()).is_loopback
    except ValueError:
        return False


def is_allowed_meter_ip(value) -> bool:
    """An IP address literal (not a host name) on loopback, a private network or the
    link-local range: the only places a Modbus TCP meter may be polled from."""
    if not isinstance(value, str) or value != value.strip():
        return False
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if address.is_loopback:
        return True                 # checked first: Python counts ::1 as "reserved" (in ::/8)
    if address.is_unspecified or address.is_multicast or address.is_reserved:
        return False
    return address.is_private or address.is_link_local


def _exact_keys(where, section, expected):
    missing, unknown = expected - set(section), set(section) - expected
    if missing:
        raise ConfigError(f"{where}: missing key(s) {sorted(missing)}")
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {sorted(unknown)} (typo?)")


def _num(name, value):
    """A JSON number as float. Rejects true/false, which Python would treat as 1/0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{name} must be a number, got {value!r}")
    return float(value)


def _optional_num(section, key):
    return _num(f"tariff.{key}", section[key]) if key in section else None


def _check(name, value, *, low=None, high=None, low_inclusive=True, high_inclusive=True):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ConfigError(f"{name} must be a finite number, got {value!r}")
    if low is not None and (value < low if low_inclusive else value <= low):
        raise ConfigError(f"{name} must be {'>=' if low_inclusive else '>'} {low}, got {value}")
    if high is not None and (value > high if high_inclusive else value >= high):
        raise ConfigError(f"{name} must be {'<=' if high_inclusive else '<'} {high}, got {value}")


def _check_text(name, value):
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be a non-empty string")


def _parse_windows(raw):
    if not isinstance(raw, list):
        raise ConfigError("tariff.peak_windows must be a list")
    windows = []
    for i, item in enumerate(raw):
        where = f"tariff.peak_windows[{i}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{where} must be an object with start and end")
        _exact_keys(where, item, {"start", "end"})
        start, end = _minute_of_day(where, item["start"]), _minute_of_day(where, item["end"])
        if start == end:
            raise ConfigError(f"{where}: start and end are equal")
        windows.append(PeakWindow(start, end))
    return tuple(windows)


def _minute_of_day(where, text):
    match = _HHMM.match(text) if isinstance(text, str) else None
    if not match:
        raise ConfigError(f"{where}: {text!r} is not a 24-hour HH:MM time")
    return int(match.group(1)) * 60 + int(match.group(2))
