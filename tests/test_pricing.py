"""CAISO wholesale-price mode: the price -> EV budget policy, the offline duck-curve
fallback, demo scenarios, the CAISO OASIS client (with recorded data, no network), the
poller, and the controller following the price."""
import asyncio
import copy
import dataclasses
import io
import json
import logging
import math
import urllib.error
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

from edge_router import dashboard, gateway, pricing
from edge_router.config import DEFAULT_CONFIG_PATH, DEMO_CONFIG_PATH, ConfigError, load_site_config

from conftest import OFF_PEAK, PEAK
from test_dashboard import demo_for, respond, strict_json
from test_server import Clock, FakeCharger, cycle, make, measure, plug, run

LA = "America/Los_Angeles"
NODE = "TH_NP15_GEN-APND"
NOW = datetime(2026, 12, 6, 18, 22, tzinfo=timezone.utc)       # 10:22 PST


def local(hour, minute=0):
    """A December day at hour:minute site-local (PST, UTC-8)."""
    return datetime(2026, 12, 6, hour, minute, tzinfo=timezone.utc) + timedelta(hours=8)


@pytest.fixture
def pcfg(cfg):
    """The test site in CAISO price mode: usable 480 kW, peak cap 5 kW, boost <= $20,
    throttle >= $150."""
    return dataclasses.replace(cfg, pricing_mode="caiso_lmp", caiso_live_fetch=True,
                               caiso_poll_interval_s=30.0, caiso_max_age_s=600.0,
                               price_boost_below_usd_per_mwh=20.0, price_throttle_above_usd_per_mwh=150.0)


# --------------------------------------------------------------------------- policy

def test_offline_schedule_is_a_duck_curve(cfg):
    curve = pricing.OFFLINE_DUCK_CURVE
    assert len(curve) == 24
    midday, evening = min(curve[9:16]), max(curve[16:22])
    assert midday < 0 < evening                                 # solar glut below $0, evening ramp
    assert curve.index(max(curve)) in range(17, 21)
    assert pricing.offline_price(cfg, local(12)) == -12.0
    assert pricing.offline_price(cfg, local(19)) == 210.0


def test_offline_price_interpolates_in_site_local_time(cfg):
    assert pricing.offline_price(cfg, local(18, 30)) == pytest.approx((165.0 + 210.0) / 2)
    assert pricing.offline_price(cfg, local(23, 30)) == pytest.approx((50.0 + 45.0) / 2)   # wraps to 00:00
    # The same instant expressed in another zone gives the same price.
    assert pricing.offline_price(cfg, local(12).astimezone(timezone(timedelta(hours=5)))) == -12.0
    with pytest.raises(ValueError):
        pricing.offline_price(cfg, datetime(2026, 12, 6, 12, 0))


@pytest.mark.parametrize("price, cap", [
    (-150.0, None), (-12.0, None), (0.0, None), (20.0, None),   # boost: no price cap
    (150.0, 5.0), (240.0, 5.0), (2000.0, 5.0),                  # throttle: the peak cap
    (85.0, 480.0 - (480.0 - 5.0) * 0.5),                        # halfway: linear
])
def test_price_cap(pcfg, price, cap):
    assert pricing.price_cap_kw(price, pcfg) == (None if cap is None else pytest.approx(cap))


def test_price_cap_never_rises_with_the_price(pcfg):
    caps = [pricing.price_cap_kw(p, pcfg) for p in range(-50, 300, 5)]
    caps = [math.inf if c is None else c for c in caps]
    assert all(a >= b for a, b in zip(caps, caps[1:]))


@pytest.mark.parametrize("price, action", [(-12.0, "boost"), (20.0, "boost"), (20.01, "moderate"),
                                           (149.99, "moderate"), (150.0, "throttle"), (240.0, "throttle")])
def test_price_action(pcfg, price, action):
    assert pricing.price_action(price, pcfg) == action


# --------------------------------------------------------------------------- the price in force

def feed_for(cfg, wall=NOW):
    clock = Clock(wall)
    return pricing.PriceFeed(cfg, monotonic=clock.monotonic, clock=clock.now), clock


def test_without_a_live_price_the_offline_schedule_applies(pcfg):
    feed, _ = feed_for(pcfg, local(19))
    reading = feed.current()
    assert (reading.source, reading.usd_per_mwh) == ("offline_cache", 210.0)
    assert feed.price_for_budget() == 210.0


def test_live_price_is_used_while_fresh(pcfg):
    feed, clock = feed_for(pcfg)
    feed.set_live(45.62, NOW - timedelta(minutes=2))
    assert feed.current() == pricing.PriceReading(45.62, "live", NOW - timedelta(minutes=2))
    clock.advance(pcfg.caiso_max_age_s - 1)
    assert feed.current().source == "live"
    clock.advance(2)                                            # no new fetch for too long
    assert feed.current().source == "offline_cache"


def test_live_price_for_an_old_interval_is_not_used(pcfg):
    """CAISO answering with data from long ago (or a wrong system clock) is not 'live'."""
    feed, _ = feed_for(pcfg)
    feed.set_live(45.62, NOW - timedelta(seconds=pcfg.caiso_max_age_s + 60))
    assert feed.current().source == "offline_cache"


def test_failed_fetch_falls_back_at_once(pcfg, caplog):
    """Wi-Fi off: the next failed fetch switches to the offline schedule immediately,
    without waiting for the last live price to age out."""
    feed, _ = feed_for(pcfg)
    feed.set_live(45.62, NOW)
    with caplog.at_level(logging.INFO, logger="edge_ocpp_router"):
        feed.set_unavailable("cannot reach CAISO (Network is unreachable)")
        feed.set_unavailable("cannot reach CAISO (Network is unreachable)")
        reading = feed.current()
        assert reading.source == "offline_cache"
        assert reading.usd_per_mwh == pytest.approx(pricing.offline_price(pcfg, NOW))
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1 and "offline price schedule" in warnings[0]    # once, not per poll
        feed.set_live(50.0, NOW)
        assert feed.current().source == "live"
        assert any("restored" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("scenario, price", [("solar_glut", -12.0), ("evening_spike", 240.0)])
def test_scenario_overrides_live_and_offline_prices(pcfg, scenario, price):
    feed, _ = feed_for(pcfg)
    feed.set_scenario(scenario)
    assert feed.current() == pricing.PriceReading(price, "scenario", None)
    feed.set_live(45.0, NOW)
    assert feed.current().usd_per_mwh == price                  # still the scenario
    feed.set_scenario("live")
    assert feed.current() == pricing.PriceReading(45.0, "live", NOW)


def test_pricing_mode(pcfg):
    feed, _ = feed_for(dataclasses.replace(pcfg, pricing_mode="pge_tou"))
    assert feed.price_for_budget() is None                      # PG&E mode: the price only shows
    feed.set_mode("caiso_lmp")
    assert feed.price_for_budget() is not None
    for bad in ("caiso", "", None):
        with pytest.raises(ValueError):
            feed.set_mode(bad)
    with pytest.raises(ValueError):
        feed.set_scenario("blackout")
    assert feed.mode == "caiso_lmp" and feed.scenario == "live"


@pytest.mark.parametrize("price", [math.nan, math.inf, -math.inf, 99999.0, -5000.0, "45", True, None])
def test_implausible_live_prices_are_rejected(pcfg, price):
    feed, _ = feed_for(pcfg)
    with pytest.raises(ValueError):
        feed.set_live(price, NOW)
    assert feed.current().source == "offline_cache"


def test_live_interval_must_have_a_time_zone(pcfg):
    with pytest.raises(ValueError):
        feed_for(pcfg)[0].set_live(40.0, datetime(2026, 12, 6, 18, 0))


def test_snapshot_is_strict_json(pcfg):
    feed, _ = feed_for(pcfg, local(12))
    snap = strict_json(feed.snapshot())
    assert snap["source"] == "offline_cache" and snap["usd_per_mwh"] == -12.0
    assert snap["action"] == "boost" and snap["cap_kw"] is None and snap["applies"] is True
    assert snap["local_hour"] == 12.0 and len(snap["curve"]) == 24
    assert [m["id"] for m in snap["modes"]] == ["pge_tou", "caiso_lmp"]
    assert [s["id"] for s in snap["scenarios"]] == ["live", "solar_glut", "evening_spike"]
    feed.set_scenario("evening_spike")
    snap = strict_json(feed.snapshot())
    assert (snap["action"], snap["cap_kw"], snap["source"]) == ("throttle", 5.0, "scenario")


# --------------------------------------------------------------------------- CAISO OASIS client

HEADER = ("INTERVALSTARTTIME_GMT,INTERVALENDTIME_GMT,OPR_DT,OPR_HR,NODE_ID_XML,NODE_ID,NODE,MARKET_RUN_ID,"
          "LMP_TYPE,XML_DATA_ITEM,PNODE_RESMRID,GRP_TYPE,POS,VALUE,OPR_INTERVAL,GROUP")


def row(start, lmp_type, value, node=NODE):
    end = start + timedelta(minutes=5)
    fmt = lambda t: t.strftime("%Y-%m-%dT%H:%M:%S-00:00")
    item = {"LMP": "LMP_PRC", "MCC": "LMP_CONG_PRC", "MCE": "LMP_ENE_PRC"}[lmp_type]
    return (f"{fmt(start)},{fmt(end)},2026-12-06,10,{node},{node},{node},RTM,{lmp_type},{item},{node},"
            f"ALL_APNODES,0,{value},1,1")


def oasis_zip(text, name="20261206_20261206_PRC_INTVL_LMP_RTM_20261206_10_21_40_v3.csv"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, text)
    return buffer.getvalue()


def recorded_response():
    """The shape of a real OASIS answer (rows out of order, several LMP components)."""
    t = datetime(2026, 12, 6, 18, 5, tzinfo=timezone.utc)
    rows = [row(t + timedelta(minutes=15), "MCC", 15.9), row(t + timedelta(minutes=15), "LMP", 49.37952),
            row(t, "LMP", 44.08578), row(t + timedelta(minutes=10), "LMP", 47.92906),
            row(t + timedelta(minutes=20), "LMP", 45.62528),        # 18:25: not started at 18:22
            row(t + timedelta(minutes=15), "LMP", 999.0, node="OTHER_NODE")]
    return oasis_zip("\n".join([HEADER, *rows]) + "\n")


def test_parse_picks_the_latest_started_lmp_interval():
    start, price = pricing.parse_caiso_zip(recorded_response(), NODE, NOW)
    assert start == datetime(2026, 12, 6, 18, 20, tzinfo=timezone.utc)
    assert price == 49.37952


def test_parse_reports_caiso_errors():
    xml = ("<?xml version='1.0'?><m:OASISReport xmlns:m='x'><m:MessagePayload><m:RTO><m:ERROR>"
           "<m:ERR_CODE>1000</m:ERR_CODE><m:ERR_DESC>No data returned for the specified selection"
           "</m:ERR_DESC></m:ERROR></m:RTO></m:MessagePayload></m:OASISReport>")
    with pytest.raises(pricing.CaisoError, match="No data returned"):
        pricing.parse_caiso_zip(oasis_zip(xml, "report.xml"), NODE, NOW)


@pytest.mark.parametrize("data, message", [
    (b"<html>maintenance</html>", "not a CAISO"),
    (oasis_zip(HEADER + "\n"), "no real-time LMP"),
    (oasis_zip(HEADER + "\n" + row(NOW - timedelta(minutes=5), "MCC", 10.0)), "no real-time LMP"),
    (oasis_zip(HEADER + "\n" + row(NOW - timedelta(minutes=5), "LMP", "abc")), "unexpected"),
    (oasis_zip(HEADER + "\n" + row(NOW - timedelta(minutes=5), "LMP", 99999)), "implausible"),
    (oasis_zip(HEADER + "\n" + row(NOW - timedelta(minutes=5), "LMP", "nan")), "implausible"),
    (oasis_zip("a,b\n1,2\n"), "no real-time LMP"),
])
def test_parse_rejects_bad_data(data, message):
    with pytest.raises(pricing.CaisoError, match=message):
        pricing.parse_caiso_zip(data, NODE, NOW)


def test_caiso_url():
    url = pricing.caiso_url(NODE, NOW)
    assert url.startswith("https://oasis.caiso.com/oasisapi/SingleZip?")
    for part in ("queryname=PRC_INTVL_LMP", "market_run_id=RTM", f"node={NODE}", "resultformat=6",
                 "startdatetime=20261206T17:52-0000", "enddatetime=20261206T18:27-0000"):
        assert part in url


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_fetch_with_a_working_connection():
    requests = []

    def urlopen(request, timeout):
        requests.append((request.full_url, timeout, request.get_header("User-agent")))
        return FakeResponse(recorded_response())
    assert pricing.fetch_caiso_lmp(NODE, NOW, urlopen=urlopen) == (
        datetime(2026, 12, 6, 18, 20, tzinfo=timezone.utc), 49.37952)
    url, timeout, agent = requests[0]
    assert url == pricing.caiso_url(NODE, NOW) and timeout == pricing.FETCH_TIMEOUT_S
    assert agent == "edge-ocpp-router"


@pytest.mark.parametrize("error, message", [
    (urllib.error.URLError(OSError(101, "Network is unreachable")), "cannot reach CAISO"),
    (urllib.error.URLError("[Errno -3] Temporary failure in name resolution"), "cannot reach CAISO"),
    (TimeoutError("timed out"), "cannot reach CAISO"),
    (urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None), "HTTP 429"),
])
def test_fetch_without_internet_raises_caiso_error(error, message):
    def urlopen(request, timeout):
        raise error
    with pytest.raises(pricing.CaisoError, match=message):
        pricing.fetch_caiso_lmp(NODE, NOW, urlopen=urlopen)


def test_fetch_refuses_an_oversized_response():
    big = FakeResponse(b"x" * (pricing.MAX_RESPONSE_BYTES + 10))
    with pytest.raises(pricing.CaisoError, match="too large"):
        pricing.fetch_caiso_lmp(NODE, NOW, urlopen=lambda request, timeout: big)


# --------------------------------------------------------------------------- the poller

async def poll_once(feed, fetch):
    """Run the poller until its first attempt has been recorded, then stop it."""
    woke = asyncio.Event()
    task = asyncio.create_task(pricing.caiso_poller(feed, fetch, wake=woke.set))
    try:
        await asyncio.wait_for(woke.wait(), 5)
        assert not task.done()                                  # still polling after the attempt
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_poller_uses_the_live_price(pcfg):
    feed = pricing.PriceFeed(pcfg)
    now = datetime.now(timezone.utc)
    asyncio.run(poll_once(feed, lambda node: (now, 42.5)))
    assert feed.current() == pricing.PriceReading(42.5, "live", now)


@pytest.mark.parametrize("failure", [pricing.CaisoError("cannot reach CAISO (Network is unreachable)"),
                                     RuntimeError("unexpected"), ValueError("bad")])
def test_poller_falls_back_offline_and_keeps_running(pcfg, failure, caplog):
    feed = pricing.PriceFeed(pcfg)
    feed.set_live(42.5, datetime.now(timezone.utc))

    def fetch(node):
        raise failure
    with caplog.at_level(logging.WARNING, logger="edge_ocpp_router"):
        asyncio.run(poll_once(feed, fetch))
    assert feed.current().source == "offline_cache" and feed.last_error
    assert any("offline price schedule" in r.getMessage() for r in caplog.records)


def test_poller_rejects_an_implausible_live_price(pcfg):
    feed = pricing.PriceFeed(pcfg)
    asyncio.run(poll_once(feed, lambda node: (datetime.now(timezone.utc), math.nan)))
    assert feed.current().source == "offline_cache"


# --------------------------------------------------------------------------- the EV budget

def decide(cfg, price, *, load=100.0, now=OFF_PEAK, grid=None, age=1.0):
    return gateway.decide_ev_budget(cfg, load, age, grid, None if grid is None else 1.0, now,
                                    price_usd_per_mwh=price)


def test_boost_ignores_the_peak_window_but_not_the_building(pcfg):
    d = decide(pcfg, -12.0, load=100.0, now=PEAK)
    assert (d.cap_kw, d.cap_source, d.price_usd_per_mwh) == (None, None, -12.0)
    assert d.budget_kw == pytest.approx(600.0 - 100.0 - 120.0)  # all the headroom, no more
    d = decide(pcfg, -12.0, load=470.0, now=PEAK)
    assert d.budget_kw == pytest.approx(10.0)                    # cheap power never trips a breaker


def test_throttle_off_peak(pcfg):
    d = decide(pcfg, 240.0, now=OFF_PEAK)
    assert (d.cap_kw, d.cap_source, d.budget_kw) == (5.0, "price", 5.0)


def test_moderate_price_takes_the_lower_of_cap_and_headroom(pcfg):
    d = decide(pcfg, 85.0, load=100.0)
    assert d.cap_source == "price" and d.cap_kw == pytest.approx(242.5)
    assert d.budget_kw == pytest.approx(242.5)
    d = decide(pcfg, 85.0, load=400.0)
    assert d.budget_kw == pytest.approx(80.0)                   # the building is the tighter limit


def test_stale_telemetry_still_holds_the_safe_floor_on_a_cheap_price(pcfg):
    d = decide(pcfg, -12.0, age=pcfg.telemetry_stale_after_s + 1)
    assert d.telemetry_stale and d.budget_kw == pcfg.stale_floor_kw


def test_live_grid_signal_still_wins_over_the_price(pcfg):
    d = decide(pcfg, -12.0, grid=50.0)
    assert (d.cap_source, d.cap_kw, d.budget_kw) == ("grid", 50.0, 50.0)


@pytest.mark.parametrize("price", [math.nan, math.inf, True])
def test_unusable_price_falls_back_to_the_peak_windows(pcfg, price):
    d = decide(pcfg, price, now=PEAK)
    assert (d.cap_source, d.cap_kw, d.price_usd_per_mwh) == ("peak", 5.0, None)


def test_without_a_price_nothing_changes(cfg):
    assert decide(cfg, None, now=PEAK).cap_source == "peak"
    assert decide(cfg, None, now=OFF_PEAK).cap_source is None


# --------------------------------------------------------------------------- the controller

def site(cfg, wall):
    cs, clock = make(cfg, Clock(wall))
    for charger_id, soc in (("CP_1", 20.0), ("CP_2", 50.0), ("CP_3", 80.0)):
        FakeCharger(cs, charger_id)
        plug(cs, charger_id, soc=soc)
    return cs, clock


def settle(cs, other_kw=100.0, cycles=4):
    for _ in range(cycles):
        measure(cs, other_kw)
        run(cycle(cs))
    return cs.last_plan


def total_kw(plan):
    return sum(plan.send_w.values()) / 1000.0


def test_controller_follows_the_demo_scenarios(cfg, caplog):
    """At 17:00 (PG&E peak) a solar glut still lets the cars charge; an evening spike
    throttles them even off-peak; back in PG&E mode the peak window rules again."""
    cs, _ = site(cfg, PEAK)
    demo, _ = demo_for(cs)
    plan = settle(cs)
    assert plan.decision.cap_source == "peak" and total_kw(plan) <= 5.0

    with caplog.at_level(logging.INFO, logger="edge_ocpp_router"):
        demo.set_scenario("solar_glut")                         # also switches to CAISO mode
        assert cs.prices.mode == "caiso_lmp"
        plan = settle(cs)
        assert plan.decision.cap_source is None and plan.decision.price_usd_per_mwh == -12.0
        assert total_kw(plan) == pytest.approx(30.0, abs=0.01)  # 3 cars x 10 kW: no longer capped
        assert any("no price cap (boost)" in r.getMessage() for r in caplog.records)

        demo.set_scenario("evening_spike")
        plan = settle(cs)
        assert (plan.decision.cap_source, plan.decision.cap_kw) == ("price", 5.0)
        assert total_kw(plan) <= 5.0
        assert any("(throttle)" in r.getMessage() for r in caplog.records)

    demo.set_pricing_mode("pge_tou")
    plan = settle(cs)
    assert plan.decision.cap_source == "peak" and plan.decision.price_usd_per_mwh is None


def test_controller_uses_the_offline_schedule_without_internet(cfg):
    """CAISO mode with no live price at 19:00 local: the built-in schedule ($210) throttles."""
    cs, _ = site(dataclasses.replace(cfg, pricing_mode="caiso_lmp"), local(19))
    plan = settle(cs)
    assert plan.decision.price_usd_per_mwh == 210.0 and plan.decision.cap_source == "price"
    assert total_kw(plan) <= 5.0
    assert cs.prices.current().source == "offline_cache"


def test_controller_summary_line_shows_the_price(cfg):
    cs, _ = site(dataclasses.replace(cfg, pricing_mode="caiso_lmp"), local(19))
    plan = settle(cs)
    assert "[CAISO 210.00 $/MWh: cap 5.0 kW]" in cs._summary(plan)
    cs.prices.set_scenario("solar_glut")
    plan = settle(cs)
    assert "[CAISO -12.00 $/MWh: no price cap]" in cs._summary(plan)


# --------------------------------------------------------------------------- dashboard + demo endpoints

def test_state_includes_pricing(cfg):
    cs, _ = site(cfg, PEAK)
    settle(cs)
    state = strict_json(dashboard.build_state(cs))
    assert state["pricing"]["mode"] == "pge_tou" and state["pricing"]["applies"] is False
    assert state["site"]["price_usd_per_mwh"] is None
    cs.prices.set_scenario("evening_spike")
    cs.prices.set_mode("caiso_lmp")
    settle(cs)
    state = strict_json(dashboard.build_state(cs))
    assert state["site"]["cap_source"] == "price" and state["site"]["price_usd_per_mwh"] == 240.0
    assert state["pricing"]["source"] == "scenario" and state["pricing"]["action"] == "throttle"


def test_demo_pricing_endpoints(cfg):
    cs, _ = make(cfg)
    demo, _ = demo_for(cs)
    app = dashboard.Dashboard(cs, demo=demo)
    status, _, body, _ = respond(app, "POST", "/api/demo/pricing-mode", b'{"mode": "caiso_lmp"}')
    assert status == 200 and cs.prices.mode == "caiso_lmp"
    status, _, body, _ = respond(app, "POST", "/api/demo/price-scenario", b'{"scenario": "evening_spike"}')
    assert status == 200 and cs.prices.scenario == "evening_spike"
    assert respond(app, "POST", "/api/demo/price-scenario", b'{"scenario": "live"}')[0] == 200
    assert cs.prices.scenario == "live" and cs.prices.mode == "caiso_lmp"       # mode kept
    assert respond(app, "POST", "/api/demo/pricing-mode", b'{"mode": "pge_tou"}')[0] == 200
    assert cs.prices.mode == "pge_tou"


@pytest.mark.parametrize("path, body", [
    ("/api/demo/pricing-mode", b'{"mode": "nuclear"}'), ("/api/demo/pricing-mode", b'{"mode": 1}'),
    ("/api/demo/pricing-mode", b"{}"), ("/api/demo/price-scenario", b'{"scenario": "blackout"}'),
    ("/api/demo/price-scenario", b'{"scenario": null}'), ("/api/demo/price-scenario", b"{}"),
])
def test_demo_pricing_endpoints_reject_bad_values(cfg, path, body):
    cs, _ = make(cfg)
    demo, _ = demo_for(cs)
    assert respond(dashboard.Dashboard(cs, demo=demo), "POST", path, body)[0] == 400
    assert (cs.prices.mode, cs.prices.scenario) == ("pge_tou", "live")       # unchanged


def test_pricing_endpoints_do_not_exist_on_a_live_site(cfg):
    cs, _ = make(cfg)
    app = dashboard.Dashboard(cs)
    for path, body in (("/api/demo/pricing-mode", b'{"mode": "caiso_lmp"}'),
                       ("/api/demo/price-scenario", b'{"scenario": "solar_glut"}')):
        status, _, reply, _ = respond(app, "POST", path, body)
        assert status == 404 and b"disabled" in reply
    assert (cs.prices.mode, cs.prices.scenario) == ("pge_tou", "live")


# --------------------------------------------------------------------------- configuration

RAW = json.loads(DEFAULT_CONFIG_PATH.read_text())


def test_shipped_configs():
    shipped, demo = load_site_config(), load_site_config(DEMO_CONFIG_PATH)
    assert shipped.pricing_mode == "pge_tou" and shipped.caiso_live_fetch is False   # air-gapped by default
    assert demo.caiso_live_fetch is True and demo.caiso_poll_interval_s >= 30.0
    for cfg in (shipped, demo):
        assert cfg.caiso_node == NODE
        assert (cfg.price_boost_below_usd_per_mwh, cfg.price_throttle_above_usd_per_mwh) == (20.0, 150.0)


@pytest.mark.parametrize("key, value, message", [
    ("mode", "caiso", "pricing.mode"),
    ("mode", None, "pricing.mode"),
    ("caiso_node", "TH_NP15&x=1", "caiso_node"),
    ("caiso_node", "NODE\n", "caiso_node"),
    ("caiso_node", "", "caiso_node"),
    ("live_fetch", "yes", "live_fetch"),
    ("poll_interval_s", 5.0, "poll_interval_s"),                # CAISO refuses clients that poll this often
    ("max_age_s", 30.0, "max_age_s"),                           # not longer than the poll interval
    ("boost_below_usd_per_mwh", 200.0, "throttle_above"),       # boost must be below throttle
    ("throttle_above_usd_per_mwh", 20.0, "throttle_above"),
    ("throttle_above_usd_per_mwh", 1e9, "throttle_above"),
    ("boost_below_usd_per_mwh", "20", "boost_below"),
])
def test_bad_pricing_config(tmp_path, key, value, message):
    data = copy.deepcopy(RAW)
    data["pricing"][key] = value
    path = tmp_path / "site_config.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match=message):
        load_site_config(path)


def test_pricing_section_is_required(tmp_path):
    data = copy.deepcopy(RAW)
    del data["pricing"]
    path = tmp_path / "site_config.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match="pricing"):
        load_site_config(path)
