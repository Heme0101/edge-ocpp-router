"""208 V line-to-line phase-pair balancing (L1-L2, L2-L3, L3-L1): config, allocator, server."""
import asyncio
import dataclasses
import json
import logging
import math
import random
from fractions import Fraction

import pytest

from edge_router import dashboard, gateway, server
from edge_router import shelly_modbus as sm
from edge_router.config import (DEFAULT_CONFIG_PATH, DEMO_CONFIG_PATH, PHASE_PAIRS, PHASES, ConfigError,
                                load_site_config)
from edge_router.ocpp_meter import parse_meter_values

from test_server import FakeCharger, cycle, make, plug, power, result, run

LIMIT_A = 320.0             # 80 % of the 400 A main breaker
VOLTS = 208.0
EPS_A = 1e-9


@pytest.fixture
def pcfg(cfg):
    """A 208Y/120 V 3-phase service with 208 V chargers wired line-to-line, so phase-pair
    balancing applies: 400 A main breaker -> 320 A per conductor continuously, 500 kVA
    transformer (1388 A, not the limit). Panel limit 100 kW with a 10 kW margin (the
    breaker carries 103.8 kW continuously at PF 0.9). 48 A chargers: 9.984 kW each.
    The CT reading is the OCPP site meter on the main feeder (EVs included)."""
    return dataclasses.replace(
        cfg, service_voltage_v=VOLTS, service_phases=3, main_breaker_a=400.0, transformer_kva=500.0,
        panel_limit_kw=100.0, safety_margin_kw=10.0, charger_voltage_v=VOLTS, charger_max_current_a=48.0,
        max_charger_kw=9.984, min_charger_kw=1.44)


def with_pairs(cfg, **pairs):
    return dataclasses.replace(cfg, charger_phase_pairs=tuple(sorted(pairs.items())))


def site_meter(cs, kw, phase_a=None):
    """The OCPP site meter: total power, and optionally the current on L1, L2, L3."""
    samples = [{"value": str(kw), "measurand": "Power.Active.Import", "unit": "kW"}]
    for phase, amps in zip(PHASES, phase_a or ()):
        samples.append({"value": str(amps), "measurand": "Current.Import", "unit": "A", "phase": phase})
    result(cs, "SITE_METER", "MeterValues", {"connectorId": 0, "meterValue": [{"timestamp": "t",
                                                                               "sampledValue": samples}]})


def connect(cs, *charger_ids, soc=50):
    chargers = {cid: FakeCharger(cs, cid) for cid in charger_ids}
    for cid in charger_ids:
        plug(cs, cid, soc=soc)
    return chargers


def conductor_a(cfg, plan, values_w, building=True):
    """Amps on each conductor: building (from the plan) + each car's watts / 208 V on
    both conductors of its pair + what is reserved for offline cars."""
    amps = {phase: plan.phase_building_a[phase] if building else 0.0 for phase in PHASES}
    for key, watts in values_w.items():
        for phase in PHASE_PAIRS[plan.phase_pairs[key]]:
            amps[phase] += watts / cfg.charger_voltage_v
    return amps


def assert_within_limits(cfg, plan, values_w):
    for phase, amps in conductor_a(cfg, plan, values_w).items():
        assert amps <= LIMIT_A + EPS_A, (phase, amps)


def target(plan, charger_id):
    return plan.targets_w[(charger_id, 1)]


# ---------------------------------------------------------------- configuration

def test_shipped_208v_site_balances_phases_and_demo_480v_site_does_not():
    shipped, demo = load_site_config(DEFAULT_CONFIG_PATH), load_site_config(DEMO_CONFIG_PATH)
    assert shipped.phase_balancing and shipped.max_phase_current_a == LIMIT_A
    assert [shipped.phase_pair_for(f"CP_{i}") for i in range(1, 7)] == \
        ["L1-L2", "L2-L3", "L3-L1", "L1-L2", "L2-L3", "L3-L1"]
    assert shipped.charger_phase_pairs == ()          # the simulated chargers: assumed by rotation
    # 208 V chargers behind a transformer on a 480 V service: total kW only, as before.
    assert not demo.phase_balancing


def test_max_phase_current_follows_breaker_rating_and_transformer(pcfg):
    assert pcfg.max_phase_current_a == pytest.approx(320.0)
    assert dataclasses.replace(pcfg, breaker_100_percent_rated=True, panel_limit_kw=100.0).max_phase_current_a \
        == pytest.approx(400.0)
    # A 112.5 kVA transformer carries 312.3 A at 208 V: below the breaker's 320 A.
    small = dataclasses.replace(pcfg, transformer_kva=112.5, panel_limit_kw=90.0)
    assert small.max_phase_current_a == pytest.approx(112_500 / (math.sqrt(3) * 208))


def test_unlisted_chargers_get_a_fixed_rotating_assumed_pair(pcfg):
    assert [pcfg.phase_pair_for(f"CP_{i}") for i in range(1, 11)] == \
        ["L1-L2", "L2-L3", "L3-L1"] * 3 + ["L1-L2"]
    assert not pcfg.phase_pair_configured("CP_1")
    configured = with_pairs(pcfg, CP_1="L3-L1")
    assert configured.phase_pair_for("CP_1") == "L3-L1" and configured.phase_pair_configured("CP_1")
    # No number in the id: a fixed pair from a checksum, the same every time.
    assert pcfg.phase_pair_for("GARAGE-EAST") == pcfg.phase_pair_for("GARAGE-EAST") in PHASE_PAIRS


def write_config(tmp_path, **charger_changes):
    data = json.loads(DEFAULT_CONFIG_PATH.read_text())
    data["chargers"].update(charger_changes)
    for key in [k for k, v in charger_changes.items() if v is ...]:
        del data["chargers"][key]
    data["server"]["credentials_path"] = None
    data["server"]["session_log_path"] = None
    path = tmp_path / "site.json"
    path.write_text(json.dumps(data))
    return path


def test_phase_pairs_loaded_from_json_null_means_assumed(tmp_path):
    cfg = load_site_config(write_config(tmp_path, phase_pairs={"CP_2": "L1-L2", "CP_9": None}))
    assert cfg.charger_phase_pairs == (("CP_2", "L1-L2"),)
    assert cfg.phase_pair_for("CP_2") == "L1-L2" and cfg.phase_pair_for("CP_9") == "L3-L1"


def test_phase_pairs_key_is_optional(tmp_path):
    cfg = load_site_config(write_config(tmp_path, phase_pairs=...))
    assert cfg.charger_phase_pairs == () and cfg.phase_balancing


@pytest.mark.parametrize("pairs, message", [
    ({"CP_1": "L1-L3"}, "must be one of"),
    ({"CP_1": "l1-l2"}, "must be one of"),
    ({"CP_1": 12}, "must be one of"),
    ({"SITE_METER": "L1-L2"}, "site meter"),
    ({"": "L1-L2"}, "non-empty"),
    (["CP_1", "L1-L2"], "must be an object"),
])
def test_bad_phase_pairs_rejected(tmp_path, pairs, message):
    with pytest.raises(ConfigError, match=message):
        load_site_config(write_config(tmp_path, phase_pairs=pairs))


def test_phase_pairs_rejected_where_chargers_are_not_line_to_line():
    with pytest.raises(ConfigError, match="only applies"):
        dataclasses.replace(load_site_config(DEMO_CONFIG_PATH), charger_phase_pairs=(("CP_1", "L1-L2"),))


def test_duplicate_or_malformed_phase_pairs_rejected(pcfg):
    with pytest.raises(ConfigError, match="more than once"):
        dataclasses.replace(pcfg, charger_phase_pairs=(("CP_1", "L1-L2"), ("CP_1", "L2-L3")))
    with pytest.raises(ConfigError, match="must map"):
        dataclasses.replace(pcfg, charger_phase_pairs={"CP_1": "L1-L2"})


# ---------------------------------------------------------------- allocator (pure)

def test_water_fill_full_limit_holds_back_only_its_cars():
    weights = {c: Fraction(1) for c in "abcd"}
    caps = {c: 10_000 for c in "abcd"}
    # a, b share a limit of 6 kW; c, d are free; the total allows 30 kW.
    shares = gateway.water_fill(weights, caps, [(30_000, set("abcd")), (6_000, {"a", "b"})])
    assert shares == {"a": 3_000, "b": 3_000, "c": 10_000, "d": 10_000}


def test_water_fill_weights_and_shared_conductor():
    weights = {"x": Fraction(3), "y": Fraction(1), "z": Fraction(1)}
    caps = {c: 10_000 for c in weights}
    # x and y share a 8 kW limit: split 3:1. z then rises alone up to the total.
    shares = gateway.water_fill(weights, caps, [(15_000, set(weights)), (8_000, {"x", "y"})])
    assert shares == {"x": 6_000, "y": 2_000, "z": 7_000}


@pytest.mark.parametrize("seed", range(300))
def test_phase_path_matches_plain_allocator_when_no_conductor_is_tight(cfg, seed):
    """With room on every conductor, the phase-aware allocator gives exactly the same
    watts as the original one (priorities, caps, minimum, first come first served)."""
    rng = random.Random(seed)
    n = rng.randint(1, 12)
    weights = {f"c{i}": rng.choice([3.0, 1.5, 0.5, 0.0]) for i in range(n)}
    caps = {cid: rng.choice([1.44, 10.0, 5.0]) for cid in weights if rng.random() < 0.3}
    arrival = {cid: rng.random() for cid in weights}
    budget = rng.uniform(0, 130)
    pairs = {cid: PHASE_PAIRS[rng.choice(list(PHASE_PAIRS))] for cid in weights}
    plain = gateway.allocate_power(weights, budget, cfg, caps, arrival)
    phased = gateway.allocate_power(weights, budget, cfg, caps, arrival, phase_pairs=pairs,
                                    phase_room_w={p: 10**9 for p in PHASES})
    assert phased == plain


@pytest.mark.parametrize("seed", range(300))
def test_phase_allocation_never_exceeds_any_limit(cfg, seed):
    rng = random.Random(1000 + seed)
    n = rng.randint(1, 15)
    weights = {f"c{i}": rng.choice([3.0, 1.5, 0.5]) for i in range(n)}
    pairs = {cid: PHASE_PAIRS[rng.choice(list(PHASE_PAIRS))] for cid in weights}
    room = {p: rng.randint(0, 60_000) for p in PHASES}
    budget = rng.uniform(0, 120)
    shares = gateway.allocate_power(weights, budget, cfg, None, None, phase_pairs=pairs, phase_room_w=room)
    watts = {cid: gateway.watts_floor(kw) for cid, kw in shares.items()}
    assert sum(watts.values()) <= gateway.watts_floor(budget)
    load = gateway.phase_load_w(watts, pairs, PHASES)
    assert all(load[p] <= room[p] for p in PHASES)
    min_w, max_w = gateway.watts_ceil(cfg.min_charger_kw), gateway.watts_floor(cfg.max_charger_kw)
    assert all(w == 0 or min_w <= w <= max_w for w in watts.values())


def test_allocate_power_needs_both_phase_arguments(cfg):
    with pytest.raises(ValueError):
        gateway.allocate_power({"a": 1.0}, 10, cfg, phase_pairs={"a": ("L1", "L2")})


def test_transition_raises_need_room_on_both_conductors():
    pairs = {"a": ("L1", "L2"), "b": ("L2", "L3"), "c": ("L3", "L1")}
    committed = {"a": 5_000, "b": 5_000, "c": 5_000}
    targets = {"a": 9_000, "b": 9_000, "c": 9_000}
    room = {"L1": 11_000, "L2": 30_000, "L3": 30_000}       # L1: 10 kW committed, 1 kW left
    send = gateway.transition_safe_limits(targets, committed, 100_000, 0, {k: 1 for k in pairs}, 1_440,
                                          phase_pairs=pairs, phase_room_w=room, reserved_phase_w={})
    # a and c are on L1: only 1 kW more between them (a first, by key order); b is free.
    assert send == {"a": 6_000, "b": 9_000, "c": 5_000}
    assert gateway.phase_load_w(send, pairs, PHASES)["L1"] <= room["L1"]


def test_transition_counts_reserved_offline_cars_on_their_conductors():
    pairs = {"a": ("L1", "L2")}
    send = gateway.transition_safe_limits({"a": 9_000}, {"a": 2_000}, 100_000, 0, {"a": 1}, 1_440,
                                          phase_pairs=pairs, phase_room_w={p: 10_000 for p in PHASES},
                                          reserved_phase_w={"L1": 6_000})
    assert send == {"a": 4_000}


def test_small_cut_not_held_when_it_would_overload_a_conductor():
    pairs = {"a": ("L1", "L2"), "b": ("L2", "L3")}
    send, committed = {"a": 4_000, "b": 4_000}, {"a": 4_500, "b": 4_500}
    held = gateway.hold_small_cuts(send, committed, committed, 2_000, phase_pairs=pairs,
                                   phase_room_w={"L1": 4_200, "L2": 20_000, "L3": 20_000},
                                   reserved_phase_w={})
    assert held == {"a": 4_000, "b": 4_500}         # holding a's cut would put L1 at 4.5 kW > 4.2
    assert gateway.hold_small_cuts(send, committed, committed, 2_000) == committed   # no phases: both held


# ---------------------------------------------------------------- the controller

def test_all_ten_cars_on_l1_l2_held_to_the_conductor_limit_with_total_kw_to_spare(pcfg):
    """10 chargers all wired L1-L2 would draw 480 A on L1 and L2. The total budget (85 kW)
    allows almost all of it, but each conductor carries only 320 A: the cars share
    (320 A - building) x 208 V, and L3 carries no EV current at all."""
    cfg = with_pairs(pcfg, **{f"CP_{i}": "L1-L2" for i in range(1, 11)})
    cs, _ = make(cfg)
    connect(cs, *[f"CP_{i}" for i in range(1, 11)])
    site_meter(cs, 5.0)                  # no per-phase current: 5 kW spread evenly
    plan = cs.plan()

    building_a = 5000 / (math.sqrt(3) * VOLTS * cfg.min_power_factor)
    assert plan.phase_building_a == pytest.approx({p: building_a for p in PHASES})
    assert plan.decision.budget_kw == pytest.approx(85.0)
    room_w = math.floor((LIMIT_A - building_a) * VOLTS)
    assert all(w == room_w // 10 for w in plan.targets_w.values())
    assert sum(plan.targets_w.values()) / 1000 < plan.decision.budget_kw - 20      # total kW to spare
    amps = conductor_a(cfg, plan, plan.targets_w)
    assert amps["L1"] == amps["L2"] == pytest.approx(LIMIT_A, abs=0.05)
    assert amps["L1"] <= LIMIT_A + EPS_A
    assert plan.phase_ev_a["L3"] == 0.0
    assert_within_limits(cfg, plan, plan.send_w)


def test_heavy_l1_l2_pair_throttled_while_l3_l1_takes_free_l1_l3_room(pcfg):
    """The building loads L2 heavily (200 A). Six cars on L1-L2 share what L2 has left;
    the two on L3-L1 are on conductors with room and charge at full power."""
    cfg = with_pairs(pcfg, **{f"CP_{i}": "L1-L2" for i in range(1, 7)}, CP_7="L3-L1", CP_8="L3-L1")
    cs, _ = make(cfg)
    connect(cs, *[f"CP_{i}" for i in range(1, 9)])
    site_meter(cs, 30.0, (20.0, 200.0, 20.0))
    plan = cs.plan()

    assert plan.phase_building_a == {"L1": 20.0, "L2": 200.0, "L3": 20.0}
    l1_l2 = [target(plan, f"CP_{i}") for i in range(1, 7)]
    assert len(set(l1_l2)) == 1                                     # equal priority: equal shares
    assert l1_l2[0] == math.floor((LIMIT_A - 200.0) * VOLTS) // 6     # 4160 W each
    assert target(plan, "CP_7") == target(plan, "CP_8") == 9984      # full power
    amps = conductor_a(cfg, plan, plan.targets_w)
    assert amps["L2"] == pytest.approx(LIMIT_A) and amps["L1"] < LIMIT_A and amps["L3"] < LIMIT_A
    assert sum(plan.targets_w.values()) / 1000 < plan.decision.budget_kw


def test_building_load_on_l1_caps_l1_l2_and_l3_l1_but_not_l2_l3(pcfg, caplog):
    """A big single-phase building load on L1 (250 A). The chargers' pairs are assumed
    from their ids (CP_1, CP_4: L1-L2; CP_2, CP_5: L2-L3; CP_3, CP_6: L3-L1)."""
    cs, _ = make(pcfg)
    connect(cs, *[f"CP_{i}" for i in range(1, 7)])
    site_meter(cs, 40.0, (250.0, 20.0, 20.0))
    with caplog.at_level(logging.WARNING):
        plan = cs.plan()

    on_l1 = math.floor((LIMIT_A - 250.0) * VOLTS) // 4                 # 3640 W
    assert [target(plan, f"CP_{i}") for i in (1, 4, 3, 6)] == [on_l1] * 4
    assert target(plan, "CP_2") == target(plan, "CP_5") == 9984
    assert_within_limits(pcfg, plan, plan.targets_w)
    assert "conductor L1 at the 320 A per-phase limit" in caplog.text
    assert "ASSUMING it is wired across L1-L2" in caplog.text


def test_assumed_pair_warned_once_per_charger(pcfg, caplog):
    cs, _ = make(pcfg)
    connect(cs, "CP_1")
    site_meter(cs, 5.0)
    with caplog.at_level(logging.WARNING):
        cs.plan()
        cs.plan()
    assert caplog.text.count("CP_1 is not in chargers.phase_pairs") == 1


def test_ocpp_meter_phase_current_minus_the_cars_own_current(pcfg):
    cfg = with_pairs(pcfg, CP_1="L1-L2")
    cs, _ = make(cfg)
    connect(cs, "CP_1")
    power(cs, "CP_1", 4160)                       # 20 A on L1 and L2
    site_meter(cs, 20.0, (70.0, 50.0, 30.0))
    assert cs.plan().phase_building_a == pytest.approx({"L1": 50.0, "L2": 30.0, "L3": 30.0})


def test_offline_car_keeps_both_its_conductors_reserved(pcfg):
    """CP_2 (L1-L2) drops offline; its accepted limit stays in force, so it is reserved on
    L1 AND L2. The building loads L2 (250 A: room for 70 A = 14.56 kW of chargers)."""
    cfg = with_pairs(pcfg, CP_1="L1-L2", CP_2="L1-L2")
    cs, clock = make(cfg)
    connect(cs, "CP_1", "CP_2")
    site_meter(cs, 10.0, (20.0, 250.0, 20.0))
    run(cycle(cs))                                # both accept their limits
    room_w = math.floor(70.0 * VOLTS)
    assert sum(cs.last_plan.targets_w.values()) <= room_w
    cs.detach("CP_2", cs.chargers["CP_2"].send)   # offline: its last limit still applies
    site_meter(cs, 10.0, (20.0, 250.0, 20.0))
    plan = cs.plan()
    offline_w = cs.chargers["CP_2"].connectors[1].session.accepted_w
    assert offline_w > 0 and plan.reserved_w == offline_w
    assert target(plan, "CP_1") <= room_w - offline_w
    assert plan.phase_ev_a["L2"] * VOLTS <= room_w
    assert plan.phase_ev_a["L1"] == plan.phase_ev_a["L2"]


def test_every_limit_sent_keeps_every_conductor_within_its_limit(pcfg):
    """End to end over many cycles with the building moving between conductors: at no
    point do the limits the chargers have accepted (or may still be drawing) exceed a
    conductor's limit, once the cuts of the cycle are in."""
    cfg = with_pairs(pcfg, **{f"CP_{i}": ("L1-L2", "L2-L3", "L3-L1")[i % 3] for i in range(1, 10)})
    cs, clock = make(cfg)
    chargers = connect(cs, *[f"CP_{i}" for i in range(1, 10)])
    rng = random.Random(7)
    for _ in range(40):
        phase_a = tuple(rng.uniform(0, 300) for _ in PHASES)
        site_meter(cs, sum(phase_a) * VOLTS / math.sqrt(3) / 1000 * 0.9, phase_a)
        run(cycle(cs))
        plan = cs.last_plan
        accepted = {key: s.accepted_w or 0 for key, s in plan.sessions.items()}
        assert_within_limits(cfg, plan, accepted)
        clock.advance(2)
    assert all(c.limits() for c in chargers.values())


def test_stale_telemetry_counts_no_building_and_holds_the_floor(pcfg):
    cs, clock = make(with_pairs(pcfg, CP_1="L1-L2"))
    connect(cs, "CP_1")
    site_meter(cs, 10.0, (300.0, 300.0, 300.0))
    clock.advance(60)
    plan = cs.plan()
    assert plan.decision.telemetry_stale and plan.phase_building_a == {p: 0.0 for p in PHASES}
    assert sum(plan.targets_w.values()) <= gateway.watts_floor(pcfg.stale_floor_kw)


def test_balancing_off_on_a_site_without_line_to_line_chargers(cfg):
    cs, _ = make(cfg)
    connect(cs, "CP_1")
    site_meter(cs, 10.0, (300.0, 300.0, 300.0))
    plan = cs.plan()
    assert plan.phase_pairs is None and plan.phase_building_a is None
    assert dashboard.build_state(cs)["phases"] == {"enabled": False}


def test_dashboard_reports_each_conductor(pcfg):
    cs, _ = make(with_pairs(pcfg, CP_1="L1-L2"))
    connect(cs, "CP_1")
    site_meter(cs, 10.0, (100.0, 50.0, 20.0))
    run(cycle(cs))
    state = dashboard.build_state(cs)
    phases = state["phases"]
    assert phases["enabled"] and phases["limit_a"] == 320.0
    assert phases["conductors"]["L3"] == {"building_a": 20.0, "ev_a": 0.0, "total_a": 20.0}
    assert phases["conductors"]["L1"]["ev_a"] == pytest.approx(9984 / VOLTS, abs=0.05)
    assert [c["phase_pair"] for c in state["chargers"] if c["charger_id"] == "CP_1"] == ["L1-L2"]


# ---------------------------------------------------------------- per-phase readings

def test_ocpp_meter_keeps_per_phase_current_only_when_all_three_are_usable():
    def parse(*currents):
        samples = [{"value": str(a), "measurand": "Current.Import", "phase": p}
                   for p, a in currents]
        return parse_meter_values({"meterValue": [{"timestamp": "t", "sampledValue": samples}]})
    assert parse(("L1", 10), ("L2-N", 20), ("L3", 30)).phase_current_a == (10.0, 20.0, 30.0)
    assert parse(("L1", 10), ("L2", 20)).phase_current_a is None
    assert parse(("L1", 10), ("L2", -20), ("L3", 30)).phase_current_a is None
    assert parse(("L1", 10), ("L2", 20), ("L3", 30)).current_a == 30.0      # unchanged


def shelly(phase_currents, *, total_kw, volts=120.0):
    phases = tuple(sm.PhaseReading(volts, a, a * volts, a * volts, 1.0) for a in phase_currents)
    return sm.ShellyReading(1_765_000_000, sum(phase_currents), total_kw * 1000, total_kw * 1000, phases)


def shelly_site(pcfg, scale):
    return dataclasses.replace(pcfg, ct_source="shelly_modbus", shelly_ip="127.0.0.1", shelly_port=None,
                               shelly_unit_id=1, ct_poll_interval_s=0.5, ct_timeout_s=1.0,
                               ct_meter_stale_after_s=2.0, ct_scale_factor=scale)


def test_scaled_single_clamp_demo_spreads_the_building_evenly(pcfg):
    """The desk demo: one clamp (phase C) on a hair dryer, x 300. The scaled building load
    is spread over L1, L2 and L3, so no pair is starved because of the clamp's phase."""
    cs, _ = make(with_pairs(shelly_site(pcfg, 300.0), CP_1="L1-L2", CP_2="L2-L3", CP_3="L3-L1"))
    connect(cs, "CP_1", "CP_2", "CP_3")
    cs.record_ct_meter_reading(shelly((0.0, 0.0, 0.1), total_kw=0.1), 0.01)    # 30 kW building
    plan = cs.plan()
    each = 30_000 / (math.sqrt(3) * VOLTS * pcfg.min_power_factor)
    assert plan.phase_building_a == pytest.approx({p: each for p in PHASES})
    assert len({target(plan, cid) for cid in ("CP_1", "CP_2", "CP_3")}) == 1


def test_unscaled_three_clamp_shelly_uses_its_own_phase_currents_plus_spike(pcfg):
    cs, _ = make(with_pairs(shelly_site(pcfg, 1.0), CP_1="L1-L2"))
    cs.simulated_extra_load_kw = lambda: 30.0
    connect(cs, "CP_1")
    cs.record_ct_meter_reading(shelly((100.0, 40.0, 10.0), total_kw=18.0), 0.01)
    spike_a = 30_000 / (math.sqrt(3) * VOLTS * pcfg.min_power_factor)
    assert cs.plan().phase_building_a == pytest.approx(
        {"L1": 100.0 + spike_a, "L2": 40.0 + spike_a, "L3": 10.0 + spike_a})


def test_phase_allocation_is_fast_enough_for_a_large_site(pcfg):
    """100 chargers on a congested conductor: one cycle well under a second."""
    import time
    cfg = dataclasses.replace(pcfg, panel_limit_kw=100.0)
    cs, _ = make(cfg)
    connect(cs, *[f"CP_{i}" for i in range(1, 101)])
    site_meter(cs, 40.0, (300.0, 100.0, 100.0))
    start = time.perf_counter()
    plan = cs.plan()
    assert time.perf_counter() - start < 1.0
    assert_within_limits(cfg, plan, plan.targets_w)
