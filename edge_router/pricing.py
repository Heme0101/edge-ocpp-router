"""Wholesale-price mode: cap the EV budget by the CAISO real-time price.

In pricing mode "caiso_lmp" the EV budget follows the CAISO real-time locational marginal
price (LMP, $/MWh) at one pricing node instead of the PG&E peak windows:

    price <= boost_below_usd_per_mwh       no price cap: charge as fast as the building allows
                                           (midday solar oversupply, often below $0)
    price >= throttle_above_usd_per_mwh    capped at tariff.peak_budget_cap_kw
                                           (evening ramp, scarcity)
    in between                             a cap that falls linearly from the usable
                                           capacity to peak_budget_cap_kw

The price only ever LOWERS the budget: the building load, the safety margin and the CT
telemetry rules in gateway.decide_ev_budget always apply first, so a cheap price can
never push the site past its limit.

Where the price comes from, in order:
    1. a demo scenario, when one is selected (sim/demo.py only)
    2. the live CAISO price, fetched from the public OASIS API every poll_interval_s,
       while the last fetch succeeded and is no older than max_age_s
    3. otherwise ("CAISO Offline Cache"): a built-in, representative California
       solar duck-curve schedule by time of day. It is NOT a real price for today: it
       keeps the controller's behaviour sensible while the site has no internet.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from edge_router.config import MAX_PRICE_USD_PER_MWH, MIN_PRICE_USD_PER_MWH, PRICING_MODES, SiteConfig

log = logging.getLogger("edge_ocpp_router")

MODE_LABELS = {"pge_tou": "PG&E Peak TOU", "caiso_lmp": "CAISO Real-Time LMP ($/MWh)"}
# Demo scenarios: a fixed price, so the behaviour can be shown at any time of day.
SCENARIOS = {"live": None, "solar_glut": -12.0, "evening_spike": 240.0}
SCENARIO_LABELS = {"live": "Live Clock", "solar_glut": "Midday Solar Glut (-$12/MWh)",
                   "evening_spike": "Evening Spike ($240/MWh)"}
SOURCE_LABELS = {"live": "CAISO Live", "offline_cache": "CAISO Offline Cache", "scenario": "Demo Scenario"}

# Representative real-time prices ($/MWh) at each local hour on a sunny California day:
# cheap overnight, a morning bump, solar oversupply pushing midday prices below zero,
# then the evening ramp as solar fades and demand peaks (the "duck curve").
# Illustrative values for offline operation, not historical data.
OFFLINE_DUCK_CURVE = (
    45.0, 42.0, 40.0, 39.0, 41.0, 48.0, 55.0, 42.0,         # 00-07
    18.0, 2.0, -6.0, -10.0, -12.0, -11.0, -5.0, 8.0,       # 08-15
    38.0, 95.0, 165.0, 210.0, 150.0, 90.0, 62.0, 50.0,     # 16-23
)

CAISO_OASIS_URL = "https://oasis.caiso.com/oasisapi/SingleZip"
FETCH_TIMEOUT_S = 10.0
MAX_RESPONSE_BYTES = 1_000_000
MAX_UNZIPPED_BYTES = 5_000_000


class CaisoError(Exception):
    """No usable price: the request failed, CAISO reported an error, or the data was bad."""


# --------------------------------------------------------------------------- policy

def offline_price(cfg: SiteConfig, now: datetime) -> float:
    """The built-in schedule's price at `now` (timezone-aware), in site-local time,
    interpolated linearly between the hourly points."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local = now.astimezone(cfg.tz)
    hours = local.hour + local.minute / 60 + local.second / 3600
    hour = int(hours) % 24
    fraction = hours - int(hours)
    start, end = OFFLINE_DUCK_CURVE[hour], OFFLINE_DUCK_CURVE[(hour + 1) % 24]
    return start + (end - start) * fraction


def price_cap_kw(price: float, cfg: SiteConfig) -> float | None:
    """The EV budget cap for a wholesale price; None means no price cap."""
    low, high = cfg.price_boost_below_usd_per_mwh, cfg.price_throttle_above_usd_per_mwh
    if price <= low:
        return None
    if price >= high:
        return cfg.peak_budget_cap_kw
    usable_kw = cfg.panel_limit_kw - cfg.safety_margin_kw
    floor_kw = min(cfg.peak_budget_cap_kw, usable_kw)
    return usable_kw - (usable_kw - floor_kw) * (price - low) / (high - low)


def price_action(price: float, cfg: SiteConfig) -> str:
    """'boost', 'moderate' or 'throttle': what price_cap_kw does at this price."""
    if price <= cfg.price_boost_below_usd_per_mwh:
        return "boost"
    if price >= cfg.price_throttle_above_usd_per_mwh:
        return "throttle"
    return "moderate"


# --------------------------------------------------------------------------- the price in force

@dataclass(frozen=True)
class PriceReading:
    usd_per_mwh: float
    source: str                         # "live", "offline_cache" or "scenario"
    interval_start: datetime | None     # live: the CAISO 5-minute interval it belongs to


class PriceFeed:
    """The pricing mode, the demo scenario and the latest live CAISO price.

    monotonic / clock: the controller's clocks (CentralSystem passes its own, so tests
    can fix the time)."""

    def __init__(self, cfg: SiteConfig, *, monotonic=time.monotonic, clock=None):
        self.cfg = cfg
        self.mode = cfg.pricing_mode
        self.scenario = "live"
        self._monotonic = monotonic
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.live_price: float | None = None
        self.live_interval_start: datetime | None = None
        self.live_fetched_at: float | None = None       # monotonic
        self.live_ok = False                # False after a failed fetch: fall back at once
        self.last_error: str | None = None
        self._was_live: bool | None = None  # for logging transitions only

    def set_mode(self, mode: str):
        if mode not in PRICING_MODES:
            raise ValueError(f"mode must be one of {', '.join(PRICING_MODES)}")
        if mode != self.mode:
            log.info("pricing mode: %s", MODE_LABELS[mode])
        self.mode = mode

    def set_scenario(self, scenario: str):
        if scenario not in SCENARIOS:
            raise ValueError(f"scenario must be one of {', '.join(SCENARIOS)}")
        if scenario != self.scenario:
            log.info("price scenario: %s", SCENARIO_LABELS[scenario])
        self.scenario = scenario

    def set_live(self, price: float, interval_start: datetime):
        """A successful fetch. Raises ValueError for an implausible price."""
        if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) \
                or not MIN_PRICE_USD_PER_MWH <= price <= MAX_PRICE_USD_PER_MWH:
            raise ValueError(f"implausible price {price!r} $/MWh")
        if interval_start.tzinfo is None:
            raise ValueError("interval_start must be timezone-aware")
        self.live_price, self.live_interval_start = float(price), interval_start
        self.live_fetched_at, self.live_ok, self.last_error = self._monotonic(), True, None
        self._note_live_state()

    def set_unavailable(self, why: str):
        """A failed fetch: use the offline schedule until the next successful one."""
        self.live_ok, self.last_error = False, why
        self._note_live_state()

    def live_is_fresh(self) -> bool:
        if not self.live_ok or self.live_fetched_at is None:
            return False
        if self._monotonic() - self.live_fetched_at > self.cfg.caiso_max_age_s:
            return False
        age = (self._clock() - self.live_interval_start).total_seconds()
        return -self.cfg.caiso_max_age_s <= age <= self.cfg.caiso_max_age_s

    def current(self) -> PriceReading:
        """The price in force now (whatever the mode: the dashboard shows it either way)."""
        fixed = SCENARIOS.get(self.scenario)
        if fixed is not None:
            return PriceReading(fixed, "scenario", None)
        if self.live_is_fresh():
            return PriceReading(self.live_price, "live", self.live_interval_start)
        return PriceReading(offline_price(self.cfg, self._clock()), "offline_cache", None)

    def price_for_budget(self) -> float | None:
        """The price that caps the EV budget, or None in PG&E mode."""
        return self.current().usd_per_mwh if self.mode == "caiso_lmp" else None

    def _note_live_state(self):
        live = self.live_is_fresh()
        if live == self._was_live:
            return
        if live:
            log.info("CAISO live price %s: %.2f $/MWh at %s", "restored" if self._was_live is False else "received",
                     self.live_price, self.cfg.caiso_node)
        elif self._was_live is not None or self.cfg.caiso_live_fetch:
            log.warning("CAISO live price unavailable (%s): using the built-in offline price schedule",
                        self.last_error or "no data")
        self._was_live = live

    def snapshot(self) -> dict:
        reading = self.current()
        cap = price_cap_kw(reading.usd_per_mwh, self.cfg)
        now = self._clock()
        local = now.astimezone(self.cfg.tz)
        return {
            "mode": self.mode,
            "mode_label": MODE_LABELS[self.mode],
            "modes": [{"id": m, "label": MODE_LABELS[m]} for m in PRICING_MODES],
            "scenario": self.scenario,
            "scenario_label": SCENARIO_LABELS[self.scenario],
            "scenarios": [{"id": s, "label": SCENARIO_LABELS[s]} for s in SCENARIOS],
            "usd_per_mwh": round(reading.usd_per_mwh, 2),
            "source": reading.source,
            "source_label": SOURCE_LABELS[reading.source],
            "interval_start": None if reading.interval_start is None
            else reading.interval_start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "action": price_action(reading.usd_per_mwh, self.cfg),
            "cap_kw": None if cap is None else round(cap, 3),
            "applies": self.mode == "caiso_lmp",
            "node": self.cfg.caiso_node,
            "live_fetch": self.cfg.caiso_live_fetch,
            "live_ok": self.live_is_fresh(),
            "last_error": self.last_error,
            "live_age_s": None if self.live_fetched_at is None
            else round(self._monotonic() - self.live_fetched_at, 1),
            "boost_below": self.cfg.price_boost_below_usd_per_mwh,
            "throttle_above": self.cfg.price_throttle_above_usd_per_mwh,
            "local_hour": round(local.hour + local.minute / 60, 3),
            "curve": list(OFFLINE_DUCK_CURVE),
        }


# --------------------------------------------------------------------------- CAISO OASIS

def _oasis_time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H:%M-0000")


def caiso_url(node: str, now: datetime) -> str:
    """OASIS query for the real-time (RTM) 5-minute LMPs at `node` over the last 30 minutes."""
    query = {
        "resultformat": "6",                # CSV inside the zip
        "queryname": "PRC_INTVL_LMP",
        "version": "3",
        "startdatetime": _oasis_time(now - timedelta(minutes=30)),
        "enddatetime": _oasis_time(now + timedelta(minutes=5)),
        "market_run_id": "RTM",
        "node": node,
    }
    return f"{CAISO_OASIS_URL}?{urllib.parse.urlencode(query, safe=':')}"


def parse_caiso_zip(data: bytes, node: str, now: datetime) -> tuple[datetime, float]:
    """-> (interval start, $/MWh) of the latest LMP interval that has started by `now`.
    Raises CaisoError for an error report, bad data, or no usable interval."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        members = archive.infolist()
    except (zipfile.BadZipFile, ValueError) as error:
        raise CaisoError(f"not a CAISO OASIS response ({error})") from None
    if not members:
        raise CaisoError("empty CAISO response")
    for member in members:
        if member.file_size > MAX_UNZIPPED_BYTES:
            raise CaisoError("CAISO response too large")
    member = members[0]
    try:
        text = archive.read(member).decode("utf-8-sig")
    except (zipfile.BadZipFile, UnicodeDecodeError, OSError) as error:
        raise CaisoError(f"unreadable CAISO response ({error})") from None
    if member.filename.lower().endswith(".xml"):
        match = re.search(r"<m:ERR_DESC>(.*?)</m:ERR_DESC>", text, re.S)
        raise CaisoError(f"CAISO: {match.group(1).strip() if match else 'error report'}")

    best = None
    try:
        for row in csv.DictReader(io.StringIO(text)):
            if row.get("LMP_TYPE") != "LMP" or row.get("NODE") != node:
                continue
            start = datetime.fromisoformat(row["INTERVALSTARTTIME_GMT"]).astimezone(timezone.utc)
            if start > now + timedelta(minutes=1):
                continue                    # an interval that has not started yet
            price = float(row["VALUE"])
            if best is None or start > best[0]:
                best = (start, price)
    except (KeyError, TypeError, ValueError, csv.Error) as error:
        raise CaisoError(f"unexpected CAISO data ({error})") from None
    if best is None:
        raise CaisoError(f"no real-time LMP for {node} in the last 30 minutes")
    if not math.isfinite(best[1]) or not MIN_PRICE_USD_PER_MWH <= best[1] <= MAX_PRICE_USD_PER_MWH:
        raise CaisoError(f"implausible CAISO price {best[1]} $/MWh")
    return best


def fetch_caiso_lmp(node: str, now: datetime | None = None, *, urlopen=urllib.request.urlopen,
                    timeout: float = FETCH_TIMEOUT_S) -> tuple[datetime, float]:
    """Blocking: the latest real-time LMP at `node`. Run it in a thread."""
    now = now or datetime.now(timezone.utc)
    request = urllib.request.Request(caiso_url(node, now), headers={"User-Agent": "edge-ocpp-router"})
    try:
        with urlopen(request, timeout=timeout) as response:
            data = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise CaisoError(f"CAISO answered HTTP {error.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as error:
        reason = getattr(error, "reason", error)
        raise CaisoError(f"cannot reach CAISO ({reason})") from None
    if len(data) > MAX_RESPONSE_BYTES:
        raise CaisoError("CAISO response too large")
    return parse_caiso_zip(data, node, now)


async def caiso_poller(feed: PriceFeed, fetch=fetch_caiso_lmp, *, wake=None):
    """Fetches the live price forever (fetch runs in a thread; it must not block the
    controller). Any failure, including no internet, switches to the offline schedule
    until a fetch succeeds again. wake: called after every attempt (e.g. to replan)."""
    cfg = feed.cfg
    while True:
        try:
            start, price = await asyncio.wait_for(asyncio.to_thread(fetch, cfg.caiso_node),
                                                  FETCH_TIMEOUT_S * 2)
            feed.set_live(price, start)
        except asyncio.CancelledError:
            raise
        except CaisoError as error:
            feed.set_unavailable(str(error))
        except asyncio.TimeoutError:
            feed.set_unavailable("CAISO did not answer in time")
        except Exception as error:          # never let the price feed stop
            feed.set_unavailable(f"{type(error).__name__}: {error}")
        if wake is not None:
            wake()
        await asyncio.sleep(cfg.caiso_poll_interval_s)
