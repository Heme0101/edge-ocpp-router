"""Power-allocation math. Pure: numbers in, numbers out. No I/O, no clock, no network.

Site limits come in through a SiteConfig (loaded from site_config.json), never from
constants in this file, so every function can be tested with any site's numbers.
"""
from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from fractions import Fraction
from datetime import datetime, timezone

from edge_router import pricing
from edge_router.config import SiteConfig

TX_DEFAULT_PROFILE = "TxDefaultProfile"
TX_PROFILE = "TxProfile"
CHARGE_POINT_MAX_PROFILE = "ChargePointMaxProfile"
# One id per purpose. OCPP 1.6 replaces an installed profile that has the same
# chargingProfileId, so sharing one id would let a ChargePointMaxProfile wipe a TxProfile.
PROFILE_IDS = {TX_DEFAULT_PROFILE: 1, TX_PROFILE: 2, CHARGE_POINT_MAX_PROFILE: 3}
# The site-wide default (TxDefaultProfile on connector 0) has its own id, and per-connector
# TxDefaultProfiles sit one stack level higher, so neither ever replaces the other and the
# connector-specific one takes precedence.
SITE_DEFAULT_PROFILE_ID = 4


def available_ev_budget_kw(building_load_kw, cfg: SiteConfig):
    """Total kW all the EVs may use: limit - building load - reserve, never negative."""
    if not math.isfinite(building_load_kw) or building_load_kw < 0.0:
        return 0.0                  # a negative or garbled load is a bad reading: no spare power
    if cfg.panel_limit_kw - building_load_kw >= cfg.safety_margin_kw:
        non_idle_energy = building_load_kw + cfg.safety_margin_kw
        return cfg.panel_limit_kw - non_idle_energy
    else:
        return 0.0


def soc_weights(soc):
    """Battery % -> how urgently the car needs power (bigger = bigger share)."""
    if soc < 0:
        return 0.0                  # invalid reading: no power
    if soc < 30.0:
        return 3.0
    elif soc < 80.0:
        return 1.5
    elif soc < 100.0:
        return 0.5
    else:
        return 0.0                  # full (or above 100, invalid): no power


def energy_weights(kwh_delivered):
    """For cars that report no SoC (e.g. J1772 Level-2 AC): energy already delivered this
    session -> priority. A car that has received little is probably the emptiest."""
    if not math.isfinite(kwh_delivered) or kwh_delivered < 0.0:
        return 1.5                  # unreadable: middle priority, neither starved nor favoured
    if kwh_delivered < 10.0:
        return 3.0
    elif kwh_delivered <= 30.0:
        return 1.5
    else:
        return 0.5


def session_weight(soc, kwh_delivered):
    """SoC when the car reports it, otherwise energy delivered this session."""
    return soc_weights(soc) if soc is not None else energy_weights(kwh_delivered)


def watts_floor(kw) -> int:
    """kW -> whole watts, rounded DOWN, so rounding can never push a total over a budget.

    Floats are binary: 1.4 is stored as 1.39999999999999991, and 600 - (470.1 + 120) comes
    out as 9.899999999999977. round(..., 6) first strips that representation noise
    (it moves a value by at most half a microwatt), then floor() rounds down.
    """
    return math.floor(round(kw * 1000, 6))


def watts_ceil(kw) -> int:
    """kW -> whole watts, rounded UP: for minimums, so 'at least the minimum' stays true."""
    return math.ceil(round(kw * 1000, 6))


def split_with_cap(active, pool_kw, caps):
    """Split pool_kw among the cars in `active` ({charger_id: weight}) by weight, never
    giving a car more than its own cap (caps: {charger_id: kW}).

    A car whose share is over its cap gets exactly the cap and leaves the game; the
    power it couldn't take is shared among the cars still in play. Repeat until
    nobody is over the cap. Power left over when every car is capped goes unused.
    Works on any number type; allocate_power passes exact integers and fractions.
    """
    active = dict(active)           # work on a copy, so the caller's dict isn't changed
    result = {}
    while active:
        total_weight = sum(active.values())
        shares = {cid: pool_kw * w / total_weight for cid, w in active.items()}
        capped = [cid for cid, share in shares.items() if share > caps[cid]]
        if not capped:
            # nobody overflows: these shares are final (pool_kw isn't used again)
            result.update(shares)
            break
        for cid in capped:
            result[cid] = caps[cid]         # fill to the top
            pool_kw -= caps[cid]            # take that power out of the pool
            del active[cid]                 # and stop sharing out to this car
    return result


def allocate_power(weights, budget_kw, cfg: SiteConfig, caps=None, arrival=None, *,
                   phase_pairs=None, phase_room_w=None):
    """Decide each charger's power in kW.

    weights: {charger_id: priority weight} (see session_weight).
    budget_kw: total kW available to all EVs.
    caps: optional {charger_id: kW} per-car ceiling, e.g. min_charger_kw for a car that
          has tapered off; anything missing or higher is held to max_charger_kw.
    arrival: optional {charger_id: number}, e.g. plug-in time. When two cars have the
          same weight and only one can charge, the one that arrived FIRST keeps charging
          (first come, first served), so no car is starved by dictionary order and the
          choice does not flip back and forth between cycles. Without it: listing order.
    Returns {charger_id: kW}, every car included. Each value is a whole number of watts,
    at most its cap; the total never exceeds the budget; and a car never gets a share too
    small to charge with (under min_charger_kw): it gets 0.0 and its power goes to the others.

    phase_pairs / phase_room_w (phase-pair balancing, both or neither): {charger_id:
          ("L1", "L2")}, the two conductors each car's charger is wired across, and
          {"L1": W, "L2": W, "L3": W}, how much charger power (at the charger voltage) each
          conductor can still take. A car's power counts on BOTH of its conductors. Then
          the shares are weighted max-min fair ("water-filling"): every car rises in
          proportion to its weight until it reaches its cap, the budget runs out, or one
          of its conductors is full; a full conductor holds back only the cars on it, and
          the others keep rising. A car whose share is under the minimum sits out (the
          lowest priority one first) and the rest are shared again. With room on every
          conductor this gives exactly the same result as without phase_pairs.

    The arithmetic is exact: watts are integers and weights are Fractions, so no binary
    rounding error can creep into a share. Each share is rounded down to a whole watt.
    """
    if (phase_pairs is None) != (phase_room_w is None):
        raise ValueError("give both phase_pairs and phase_room_w, or neither")
    caps = caps or {}
    max_w = watts_floor(cfg.max_charger_kw)
    min_w = watts_ceil(cfg.min_charger_kw)
    car_caps = {cid: min(watts_floor(caps.get(cid, cfg.max_charger_kw)), max_w) for cid in weights}
    budget_w = watts_floor(budget_kw) if math.isfinite(budget_kw) and budget_kw > 0.0 else 0
    listed = {cid: i for i, cid in enumerate(weights)}
    # NaN, inf and <= 0 weights sit out, and so does a car whose cap is below the minimum.
    candidates = [cid for cid, w in weights.items()
                  if math.isfinite(w) and w > 0.0 and car_caps[cid] >= min_w]
    # Priority order: highest weight first; equal weights, first come first served.
    candidates.sort(key=lambda cid: (-weights[cid],
                                     arrival[cid] if arrival is not None else listed[cid]))

    if phase_pairs is not None:
        shares = _allocate_with_phases(candidates, weights, car_caps, budget_w, min_w,
                                       phase_pairs, phase_room_w)
        power_reserved_kw = {cid: 0.0 for cid in weights}
        power_reserved_kw.update({cid: w / 1000 for cid, w in shares.items()})
        return power_reserved_kw

    def split(count):
        active = {cid: Fraction(weights[cid]) for cid in candidates[:count]}
        return {cid: math.floor(w) for cid, w in split_with_cap(active, budget_w, car_caps).items()}

    # A car whose share is too small to charge on (under min_charger_kw) sits out and its
    # power goes to the others. Shares are proportional to weight (or held at a cap that
    # is >= the minimum), so the cars that sit out are always the LAST ones in priority
    # order, and if the first k cars all get enough, so do the first k-1. So the cars that
    # charge are the longest prefix that works, found by binary search: the same answer
    # as dropping the smallest share one at a time, in O(log n) splits instead of O(n).
    low, high = 0, len(candidates)
    while low < high:
        middle = (low + high + 1) // 2
        if all(w >= min_w for w in split(middle).values()):
            low = middle
        else:
            high = middle - 1
    shares = split(low)

    power_reserved_kw = {cid: 0.0 for cid in weights}   # everyone appears, default 0.0
    power_reserved_kw.update({cid: w / 1000 for cid, w in shares.items()})
    return power_reserved_kw


def water_fill(weights, caps, constraints):
    """Weighted max-min fair shares under several shared limits.

    weights: {car: Fraction > 0}; caps: {car: int W}; constraints: [(capacity_w, {cars})].
    Every car's share is weight x level. The level rises for all cars together; a car
    stops rising when it reaches its cap or when any limit it shares becomes full (then
    every car in that limit stops). The rest keep rising. Returns {car: Fraction W}.
    Every limit and every cap holds exactly (capacities below 0 count as 0).
    """
    shares, active = {}, set(weights)
    constraints = [(max(0, capacity), set(members) & set(weights)) for capacity, members in constraints]
    while active:
        candidates, full = [], []
        for capacity, members in constraints:
            rising = members & active
            if not rising:
                continue
            used = sum(shares[car] for car in members if car in shares)
            level = (capacity - used) / sum(weights[car] for car in rising)
            candidates.append(level)
            full.append((level, rising))
        car_levels = {car: Fraction(caps[car]) / weights[car] for car in active}
        level = max(Fraction(0), min(candidates + list(car_levels.values())))
        stopped = {car for car, car_level in car_levels.items() if car_level <= level}
        for limit_level, rising in full:
            if limit_level <= level:
                stopped |= rising
        for car in stopped:
            shares[car] = min(weights[car] * level, Fraction(caps[car]))
        active -= stopped
    return shares


def _allocate_with_phases(candidates, weights, car_caps, budget_w, min_w, phase_pairs, phase_room_w):
    """allocate_power with phase-pair limits. candidates: in priority order, highest first.
    Returns {car: int W} for the cars that charge."""
    order = list(candidates)
    while True:
        constraints = [(budget_w, set(order))]
        constraints += [(phase_room_w[phase], {car for car in order if phase in phase_pairs[car]})
                        for phase in sorted(phase_room_w)]
        shares = {car: math.floor(share) for car, share in
                  water_fill({car: Fraction(weights[car]) for car in order},
                             {car: car_caps[car] for car in order}, constraints).items()}
        too_small = [car for car in order if shares[car] < min_w]
        if not too_small:
            return shares
        # Dropping a car never lowers anyone else's share, so the others are re-shared.
        order.remove(too_small[-1])


def phase_load_w(values_w, phase_pairs, phases, reserved_phase_w=None):
    """{phase: W} on each conductor: every car's watts on both of its conductors, plus
    what is reserved there."""
    reserved_phase_w = reserved_phase_w or {}
    return {phase: reserved_phase_w.get(phase, 0)
            + sum(w for key, w in values_w.items() if phase in phase_pairs[key]) for phase in phases}


def estimate_other_load_kw(site_total_kw, ev_draws_kw, ev_draws_high_kw=None, previous_kw=None):
    """Everything on the site that is not an EV, from the main-feeder CT reading.

    The CT measures the whole site INCLUDING the chargers, so the chargers' draw is
    subtracted. Each car's draw at the CT instant is only known within bounds: low
    (ev_draws_kw) and high (ev_draws_high_kw). They differ when a car's limit changed
    after its last power reading, since it may or may not have followed yet. So the
    other loads are known to lie in the band

        [site_total - sum(high), site_total - sum(low)].

    Without a previous estimate, the top of the band is used: the most the other loads
    can be, which is the safe side. With one, the previous estimate is kept but clamped
    into the band, so it moves only when the CT reading proves the other loads moved.
    A CT rise fully explained by our own raise changes nothing. When every reading is
    current, the band is a single value and the estimate is exact, with no lag.
    A negative result (meters briefly disagreeing) is treated as 0. The result is rounded
    UP to a whole watt: a bigger other load means a smaller EV budget, the safe direction.
    """
    upper = site_total_kw - sum(ev_draws_kw)
    lower = upper if ev_draws_high_kw is None else site_total_kw - sum(ev_draws_high_kw)
    estimate = upper if previous_kw is None else min(max(previous_kw, lower), upper)
    return max(0, watts_ceil(estimate)) / 1000


def hold_small_cuts(send_w, committed_w, accepted_w, tolerance_w, *, phase_pairs=None,
                    phase_room_w=None, reserved_phase_w=None):
    """Skip cuts too small to matter, bounded across the whole site.

    A cut smaller than the CT meter's own accuracy only chases measurement noise and
    costs a message per charger per reading. Cuts are held (the car keeps its accepted
    limit) smallest first, as long as the TOTAL held back across all chargers stays
    within tolerance_w (the meter's accuracy). Anything beyond that, and any cut that
    stops a car (to 0 W), goes out at once. Only a car whose accepted limit is known and
    has nothing newer in flight can be held. Integer watts.
    With phase_pairs / phase_room_w / reserved_phase_w (see transition_safe_limits), a
    cut is only held if both of its conductors stay within their limit.
    """
    result = dict(send_w)
    cuts = sorted((committed_w[key] - watts, str(key), key) for key, watts in send_w.items()
                  if 0 < watts < committed_w[key] and accepted_w.get(key) == committed_w[key])
    load = (phase_load_w(result, phase_pairs, phase_room_w, reserved_phase_w)
            if phase_pairs is not None else None)
    held = 0
    for size, _, key in cuts:
        if held + size > tolerance_w:
            break
        if load is not None:
            if any(load[phase] + size > phase_room_w[phase] for phase in phase_pairs[key]):
                continue
            for phase in phase_pairs[key]:
                load[phase] += size
        result[key] = committed_w[key]
        held += size
    return result


def transition_safe_limits(targets_w, committed_w, budget_w, reserved_w, priority, min_w, *,
                           phase_pairs=None, phase_room_w=None, reserved_phase_w=None):
    """The limits that are safe to send RIGHT NOW on the way to `targets_w`.

    A charger only lowers its draw once it has accepted a new limit, so until then every
    car may still draw what it is committed to (its accepted limit, or a pending higher
    one). Decreases are therefore sent at once and in full; increases are granted only
    from headroom that exists while every other car still draws its committed amount
    (pending decreases are NOT counted as freed). Power freed by a decrease is handed out
    on the next cycle, once the decrease is confirmed. Highest priority is served first;
    a partial increase is allowed, except one that would leave a car below min_w (it
    could not charge on it, so that headroom is left for the next car).

    All values are integer watts. Guarantees: sum(result) + reserved_w <= budget_w
    whenever sum(committed) + reserved_w <= budget_w, and no car's limit ever rises
    while that would not hold.

    Phase-pair balancing: phase_pairs {key: (conductor, conductor)}, phase_room_w
    {conductor: W} and reserved_phase_w {conductor: W}. The same guarantee then holds on
    every conductor: an increase also needs headroom on BOTH of its conductors.
    """
    result, increases = {}, []
    for key, target in targets_w.items():
        if target <= committed_w[key]:
            result[key] = target                    # decrease (or no change): always safe
        else:
            increases.append(key)
            result[key] = committed_w[key]          # stays put unless headroom allows more
    headroom = budget_w - reserved_w - sum(committed_w.values())
    phase_headroom = None
    if phase_pairs is not None:
        load = phase_load_w(committed_w, phase_pairs, phase_room_w, reserved_phase_w)
        phase_headroom = {phase: phase_room_w[phase] - load[phase] for phase in phase_room_w}
    for key in sorted(increases, key=lambda k: (-priority[k], str(k))):
        if headroom <= 0:
            break
        grant = min(targets_w[key] - committed_w[key], headroom)
        if phase_headroom is not None:
            grant = min([grant] + [phase_headroom[phase] for phase in phase_pairs[key]])
            if grant <= 0:
                continue                            # a full conductor: other cars may still fit
        if result[key] + grant < min_w:
            continue
        result[key] += grant
        headroom -= grant
        if phase_headroom is not None:
            for phase in phase_pairs[key]:
                phase_headroom[phase] -= grant
    return result


@dataclass(frozen=True)
class BudgetDecision:
    budget_kw: float            # what the EVs may use in total this cycle
    telemetry_stale: bool       # True: building load unknown, budget held to the safe floor
    cap_kw: float | None        # grid, price or tariff cap that applied, if any
    cap_source: str | None      # "grid", "price", "peak" or None
    price_usd_per_mwh: float | None = None  # CAISO price mode: the price in force


def in_peak_window(cfg: SiteConfig, now: datetime) -> bool:
    """Is `now` (timezone-aware, any zone) inside a tariff peak window, in site-local time?"""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local = now.astimezone(cfg.tz)
    minute = local.hour * 60 + local.minute
    return any(window.contains(minute) for window in cfg.peak_windows)


def decide_ev_budget(cfg: SiteConfig, building_load_kw, telemetry_age_s,
                     grid_signal_cap_kw, grid_signal_age_s, now: datetime,
                     peak: bool | None = None, price_usd_per_mwh: float | None = None) -> BudgetDecision:
    """This cycle's total EV budget.

    1. Building load: fresh CT reading -> panel limit - load - margin. No reading, or one
       older than cfg.ct_stale_after_s (telemetry.stale_after_s for an OCPP site meter,
       ct_meter.stale_after_s for a Shelly on Modbus TCP) -> stale_floor_kw: not 0 W
       (which can fault EVs) and not full power (which can trip breakers).
    2. Cap: a live grid signal no older than max_age_s wins. Without one, in CAISO price
       mode (price_usd_per_mwh given) the wholesale price sets the cap (pricing.py);
       otherwise the local tariff peak windows apply. The lower of (1) and the cap is
       used, so a cheap price can never raise the budget above what the building allows.
    peak: whether a tariff peak window is in effect; None = work it out from `now`.
    """
    stale = (building_load_kw is None or telemetry_age_s is None
             or telemetry_age_s > cfg.ct_stale_after_s)
    base_kw = cfg.stale_floor_kw if stale else available_ev_budget_kw(building_load_kw, cfg)

    grid_ok = (grid_signal_cap_kw is not None and grid_signal_age_s is not None
               and math.isfinite(grid_signal_cap_kw) and grid_signal_cap_kw >= 0.0
               and 0.0 <= grid_signal_age_s <= cfg.grid_signal_max_age_s)
    price_ok = (price_usd_per_mwh is not None and not isinstance(price_usd_per_mwh, bool)
                and math.isfinite(price_usd_per_mwh))
    if grid_ok:
        cap_kw, source = grid_signal_cap_kw, "grid"
    elif price_ok:
        cap_kw = pricing.price_cap_kw(price_usd_per_mwh, cfg)
        source = None if cap_kw is None else "price"
    elif (in_peak_window(cfg, now) if peak is None else peak):
        cap_kw, source = cfg.peak_budget_cap_kw, "peak"
    else:
        cap_kw, source = None, None

    budget_kw = base_kw if cap_kw is None else min(base_kw, cap_kw)
    return BudgetDecision(budget_kw, stale, cap_kw, source, price_usd_per_mwh if price_ok else None)


# ---------------------------------------------------------------- tariff savings

QUARTER_HOUR_MINUTES = 15       # PG&E bills demand as the highest 15-minute average kW


def floor_cents(dollars) -> float:
    """Dollars rounded DOWN to the cent: an estimate of savings must never be overstated."""
    return math.floor(round(dollars * 100, 6)) / 100


def demand_charge_savings(shaved_kw, rate_per_kw) -> float:
    """The demand charge avoided: kW of monthly peak demand shaved x $/kW."""
    return floor_cents(max(0.0, shaved_kw) * rate_per_kw)


def energy_shift_savings(shifted_kwh, peak_rate_per_kwh, offpeak_rate_per_kwh) -> float:
    """Energy moved out of the peak window is bought later at the off-peak rate instead:
    kWh x (peak rate - off-peak rate)."""
    return floor_cents(max(0.0, shifted_kwh) * (peak_rate_per_kwh - offpeak_rate_per_kwh))


def unmanaged_ev_kw(actual_kw, cfg: SiteConfig, *, drawing: bool) -> float:
    """What a car would draw if nobody managed it: the charger's full rating while it is
    charging (a full or tapered car, or one that reports it is not drawing, would draw
    what it draws now). Never less than what it actually draws."""
    return max(actual_kw, cfg.max_charger_kw) if drawing else actual_kw


@dataclass
class _DemandInterval:
    key: tuple                  # (year, month, day, hour, quarter) in site-local time
    hours: float = 0.0
    actual_kwh: float = 0.0
    unmanaged_kwh: float = 0.0

    def averages(self):
        if self.hours <= 0.0:
            return None
        return self.actual_kwh / self.hours, self.unmanaged_kwh / self.hours


class SavingsTracker:
    """Peak-window demand and energy, with and without load management.

    Fed once per allocation cycle with the measured site load (the main-feeder CT, EVs
    included) and how much more the EVs would draw unmanaged. Times come from the
    caller (monotonic seconds for durations, a timezone-aware datetime for calendar
    boundaries), so it is fully testable. Counts only while a peak window is in effect
    and the CT reading is fresh.

    - Demand: averaged per 15-minute clock interval, as utilities bill it. The month's
      highest interval average is kept for the actual site and for the unmanaged site;
      the difference is the peak kW shaved. The interval in progress counts with its
      average so far.
    - Energy: kWh the EVs did not draw during the peak (unmanaged - actual), which is
      assumed to be delivered later at the off-peak rate.
    The month resets at the start of each calendar month in site-local time.
    """

    def __init__(self, cfg: SiteConfig, max_gap_s: float):
        self.cfg, self.max_gap_s = cfg, max_gap_s
        self._last_t: float | None = None
        self.month: tuple | None = None
        self._interval: _DemandInterval | None = None
        self.month_max_actual_kw = 0.0
        self.month_max_unmanaged_kw = 0.0
        self.month_shifted_kwh = 0.0
        self.run_shifted_kwh = 0.0
        self.run_max_shaved_kw = 0.0
        self.shaved_now_kw = 0.0

    def record(self, t: float, now: datetime, in_peak: bool, site_kw: float | None,
               extra_kw: float) -> float:
        """One sample. Returns the hours it counted for (0 when not counted), so the caller
        can split the shifted energy among sessions the same way."""
        gap_s = 0.0 if self._last_t is None else min(max(0.0, t - self._last_t), self.max_gap_s)
        self._last_t = t
        local = now.astimezone(self.cfg.tz)
        month = (local.year, local.month)
        if month != self.month:
            self._start_month(month)
        key = (local.year, local.month, local.day, local.hour, local.minute // QUARTER_HOUR_MINUTES)
        if self._interval is not None and self._interval.key != key:
            self._close_interval()
        counted = in_peak and site_kw is not None and math.isfinite(site_kw) and site_kw >= 0.0
        extra_kw = max(0.0, extra_kw) if math.isfinite(extra_kw) else 0.0
        self.shaved_now_kw = extra_kw if counted else 0.0
        if not counted:
            return 0.0
        self.run_max_shaved_kw = max(self.run_max_shaved_kw, extra_kw)
        if self._interval is None:
            self._interval = _DemandInterval(key)
        hours = gap_s / 3600.0
        self._interval.hours += hours
        self._interval.actual_kwh += site_kw * hours
        self._interval.unmanaged_kwh += (site_kw + extra_kw) * hours
        shifted = extra_kw * hours
        self.month_shifted_kwh += shifted
        self.run_shifted_kwh += shifted
        return hours

    def _start_month(self, month):
        self.month, self._interval = month, None
        self.month_max_actual_kw = self.month_max_unmanaged_kw = 0.0
        self.month_shifted_kwh = 0.0

    def _close_interval(self):
        averages = self._interval.averages()
        if averages is not None:
            self.month_max_actual_kw = max(self.month_max_actual_kw, averages[0])
            self.month_max_unmanaged_kw = max(self.month_max_unmanaged_kw, averages[1])
        self._interval = None

    def month_peaks_kw(self):
        """(actual, unmanaged) highest 15-minute peak-window demand this month, including
        the interval in progress."""
        actual, unmanaged = self.month_max_actual_kw, self.month_max_unmanaged_kw
        averages = self._interval.averages() if self._interval is not None else None
        if averages is not None:
            actual, unmanaged = max(actual, averages[0]), max(unmanaged, averages[1])
        return actual, unmanaged

    def snapshot(self) -> dict:
        cfg = self.cfg
        actual, unmanaged = self.month_peaks_kw()
        shaved = max(0.0, unmanaged - actual)
        result = {
            "enabled": cfg.savings_enabled,
            "rates": {"peak_demand_per_kw": cfg.peak_demand_rate_per_kw,
                      "peak_energy_per_kwh": cfg.peak_energy_rate_per_kwh,
                      "offpeak_energy_per_kwh": cfg.offpeak_energy_rate_per_kwh},
            "shaved_now_kw": round(self.shaved_now_kw, 3),
            "month": {
                "month": None if self.month is None else f"{self.month[0]:04d}-{self.month[1]:02d}",
                "peak_demand_actual_kw": round(actual, 3),
                "peak_demand_unmanaged_kw": round(unmanaged, 3),
                "peak_kw_shaved": round(shaved, 3),
                "energy_shifted_kwh": round(self.month_shifted_kwh, 3),
                "demand_savings_usd": None, "energy_savings_usd": None, "total_usd": None,
            },
            "run": {
                "max_shaved_kw": round(self.run_max_shaved_kw, 3),
                "energy_shifted_kwh": round(self.run_shifted_kwh, 3),
                "energy_savings_usd": None,
            },
        }
        if cfg.savings_enabled:
            month = result["month"]
            month["demand_savings_usd"] = demand_charge_savings(shaved, cfg.peak_demand_rate_per_kw)
            month["energy_savings_usd"] = self.energy_usd(self.month_shifted_kwh)
            month["total_usd"] = floor_cents(month["demand_savings_usd"] + month["energy_savings_usd"])
            result["run"]["energy_savings_usd"] = self.energy_usd(self.run_shifted_kwh)
        return result

    def energy_usd(self, kwh) -> float | None:
        if not self.cfg.savings_enabled:
            return None
        return energy_shift_savings(kwh, self.cfg.peak_energy_rate_per_kwh,
                                    self.cfg.offpeak_energy_rate_per_kwh)


def build_charging_profile(connector_id: int, allocated_kw: float, cfg: SiteConfig,
                           purpose: str = TX_DEFAULT_PROFILE, transaction_id: int | None = None,
                           start_schedule: datetime | None = None) -> list:
    """An OCPP 1.6J SetChargingProfile CALL that limits the charger to allocated_kw.

    TxProfile needs the running transaction's id. ChargePointMaxProfile limits the whole
    charger, so it goes to connector 0 and, having no transaction to be relative to, is
    Absolute from start_schedule. A TxDefaultProfile on connector 0 is the site default
    every new session starts under (see SITE_DEFAULT_PROFILE_ID).
    """
    if purpose not in PROFILE_IDS:
        raise ValueError(f"unknown charging profile purpose {purpose!r}")
    if purpose == TX_PROFILE and transaction_id is None:
        raise ValueError("a TxProfile needs the transaction_id it applies to")
    if purpose == CHARGE_POINT_MAX_PROFILE:
        if connector_id != 0:
            raise ValueError("a ChargePointMaxProfile must go to connector 0")
        if start_schedule is None or start_schedule.tzinfo is None:
            raise ValueError("a ChargePointMaxProfile needs a timezone-aware start_schedule")
    elif connector_id < (1 if purpose == TX_PROFILE else 0):
        raise ValueError(f"invalid connector_id {connector_id} for {purpose}")

    if not math.isfinite(allocated_kw):
        allocated_kw = 0.0              # never put Infinity/NaN on the wire
    watts = float(watts_floor(max(0.0, allocated_kw)))     # whole watts, rounded down

    # Below the minimum a charger can't regulate --> snaps cleanly to 0 W
    if watts < watts_ceil(cfg.min_charger_kw):
        watts = 0.0

    schedule = {
        "chargingRateUnit": "W",
        "chargingSchedulePeriod": [{"startPeriod": 0, "limit": watts}],
    }
    site_default = purpose == TX_DEFAULT_PROFILE and connector_id == 0
    profile = {
        "chargingProfileId": SITE_DEFAULT_PROFILE_ID if site_default else PROFILE_IDS[purpose],
        "stackLevel": 1 if purpose == TX_DEFAULT_PROFILE and not site_default else 0,
        "chargingProfilePurpose": purpose,
        "chargingProfileKind": "Relative",
        "chargingSchedule": schedule,
    }
    if purpose == TX_PROFILE:
        profile["transactionId"] = transaction_id
    if purpose == CHARGE_POINT_MAX_PROFILE:
        profile["chargingProfileKind"] = "Absolute"
        schedule["startSchedule"] = utc_iso(start_schedule)

    payload = {"connectorId": connector_id, "csChargingProfiles": profile}
    return [2, str(uuid.uuid4()), "SetChargingProfile", payload]


def profile_limit_w(message) -> float:
    """The watt limit inside a message built by build_charging_profile."""
    schedule = message[3]["csChargingProfiles"]["chargingSchedule"]
    return schedule["chargingSchedulePeriod"][0]["limit"]


def utc_iso(moment: datetime) -> str:
    """2026-11-23T21:04:05Z"""
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
