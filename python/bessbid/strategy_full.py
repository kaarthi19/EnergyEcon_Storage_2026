"""The full strategy: Regulation base plus a planned, always-clearing energy overlay.

Layers
------
0. **Regulation** in every period: ``power - |energy MW|`` at the AS floor price, one band.
   No Primary or Contingency (Regulation clears above both in every training period, and
   every split tried loses money; see the README).
1. **Energy overlay.** Fixed-quantity energy offers that always clear (discharge at the
   floor price, charge at the cap price), so the cleared MW equal the offered MW in both a
   price-maker and a price-taker evaluation and our own code knows the SOC exactly without
   any feedback from EMA. Quantities come from an SOC dynamic programme
   (:mod:`bessbid.planner`) on forecast values that include our own price impact (the
   forecast stack is cleared with our offer inside the LP, averaged over net-demand error
   nodes). An optional correction (``event_bias``, off by default) shifts the forecast
   energy price inside event windows by the mean residual of past events
   (:mod:`bessbid.eventbias`); it cut the forecast error but did not add value.
2. **Events.** The same programme covers the 19-day stress event: the month-ahead values
   (one decision at the first period's gate) see the calendar's event days, so the
   continuation value makes the battery arrive full; inside event windows discharge may go
   up to 100 MW, and charging is banned with ``objective = 'legacy'`` or
   ``no_charge_in_events = True`` (the FAQ objective allows it by default). An optional exception (``event_recharge``, off by
   default) lifts the ban in cheap night periods of the 19-day windows, so the battery can
   refill for the second surge morning; it lost money in Sep and Oct (docs/strategy.md).
3. **Guards at each period's gate.** At ``T - 65 min`` the lead-2 h forecast of T (T's own
   pre-dispatch vintage) may cancel a planned charge when the forecast margin is thin, a
   reserve shortfall or an energy spike is forecast. The policy of the day's programme is
   defined for every SOC, so the rest of the day continues optimally from the new SOC.

Information rules
-----------------
* the forecaster is fitted at 00:00 of the day before the month (Oct 31 for November),
  with the net-demand history capped at that cut, as in November;
* month-ahead values: decision time = gate of the month's first period;
* day D's plan: decision time = 00:00 of D-1 (legal for every period of D);
* the guard (and the optional lead-2 refinement) for period T: decision time T - 65 min;
* bids of earlier periods are our own decisions, and always-clearing, so the SOC at T is
  known at any earlier decision time.

Every forecast and value call records an audit entry; ``generate`` ends with
``infoset.assert_no_leak()``.

SOC
---
The programme works on the binding SOC ``Y = s0 + eta_c_max * N`` (see :mod:`bessbid.soc`),
which keeps the SOC inside [5 % + margin, 95 % - margin] under every efficiency convention,
and ends the month with SOC >= ``cfg.terminal_soc_frac`` under every convention. The final
bids are re-checked under each convention separately.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

import numpy as np
import pandas as pd

from .bids import PeriodBid, energy_fixed, make_period_bid, offered_capacity, round_mw
from .config import Config, coerce_fields
from .periods import month_slots, parse_month
from .planner import (
    LEVELS,
    NEG,
    FaqReserveModel,
    StageValues,
    ValueModel,
    ladder_prices,
    action_prices,
    dp_backward,
    dp_backward_ramp,
    make_action_grid,
    ramp_active,
    ramp_ok,
    soften_end_values,
    terminal_values,
)
from .soc import (DeviationTracker, binding_of_y, check_soc, faq_soc_of_y, net_stored, plan_coord,
                  regulation_cap, soc_paths, y_terminal_min)

__all__ = ["FullParams", "FullStrategy", "plan_month", "plan_config", "baseline_regulation_mw", "uses_overlay"]


#: stacked reserve product of the FAQ objective -> ValueModel / ladder key
_STACK = {"contingency": "C", "primary": "P", "none": None}


@dataclass(frozen=True)
class FullParams:
    # ---- objective (docs/formulation.md Eq. (31)-(35)) ----------------------------------------
    #: 'faq': the stage values include the reserves EMA's FAQ engine schedules at each
    #: start-of-period SOC (signed capacity row, strict upward SOC cap, optionally the
    #: two-sided Regulation row), and the bids offer them; 'legacy': the pre-FAQ objective
    #: (13) with Regulation 100 - |x| (reproduces the pre-FAQ workbook with
    #: capacity_rule = 'strict')
    objective: str = "faq"
    #: weight of the two-sided Regulation reading (Eq. (27d)) in the expected stage value, in
    #: [0, 1]; or 'maxmin': offer only what both readings schedule and value that
    p_reg_two_sided: float | str = "maxmin"
    #: reserve MW offered: 'one_sided' (the allocation feasible under the one-sided rows, not
    #: cut there at the planned efficiency), 'two_sided' (feasible under both readings at the
    #: planned efficiency sqrt(0.85)), 'union' (one-sided Regulation and the larger stacked
    #: reserve of the two). Ignored when p_reg_two_sided = 'maxmin', which always offers
    #: 'two_sided'; the plan info records the effective mode as info['faq']['offer']
    faq_offer: str = "one_sided"
    #: reserve stacked on Regulation when the SOC cap leaves room (in practice while charging,
    #: FAQ Q11): 'contingency', 'primary' or 'none'
    faq_stack: str = "contingency"
    #: efficiency conventions the plan keeps the SOC limits under: 'faq' (the square-root
    #: split only, FAQ Q7), 'all' (every pair in cfg.efficiency_conventions) or 'auto' ('faq'
    #: with objective 'faq', 'all' with 'legacy')
    soc_conventions: str = "auto"
    #: SOC margin of the FAQ objective's plan (MWh), for the SOC limits and the reserve cap;
    #: None: cfg.soc_margin_mwh. The legacy objective always uses cfg.soc_margin_mwh. The SOC
    #: path of always-clearing bids is exact under the sqrt convention, so the margin only
    #: covers rounding of EMA's efficiency ("approximately 92.20 %", FAQ Q7). 0 earns the most
    #: under every engine variant, also with an engine efficiency of 0.922 or 0.9215
    #: (docs/strategy.md, "Decision evaluation")
    plan_margin_mwh: float | None = 0.0
    #: largest charge MW. Charging inside event windows is banned only with objective =
    #: 'legacy' or no_charge_in_events = True (then ``event_recharge`` can allow exceptions)
    charge_cap_mw: float = 50.0
    #: largest discharge MW outside event windows
    discharge_cap_mw: float = 50.0
    #: largest discharge MW inside event windows (19-day surge, 11-day outage)
    event_discharge_cap_mw: float = 100.0
    #: ban charging in calendar event windows; None: True with the legacy objective, False with
    #: the FAQ objective (there a charge that lifts the SOC also unlocks reserves; Aug-Oct
    #: walk-forward: +10.3k per 30 days for 'maxmin', positive in every month)
    no_charge_in_events: bool | None = None
    #: exception to that ban: 'none'; 'overnight': charging is allowed in the night hours of
    #: the 19-day stress-cycle windows (the cycle that carries the surge window), unless an
    #: 11-day window overlaps; 'overnight_all': in the night hours of every event window.
    #: Only in periods whose forecast energy price (x = 0, the plan's own ladder) is at most
    #: ``event_recharge_max_price``; the margin ban and the lead-2 h guard still apply.
    event_recharge: str = "none"
    #: night hours [start, end) of the exception, by period start time (h, 0-24; wraps)
    event_recharge_hours: tuple = (0.0, 7.0)
    #: largest forecast energy price (S$/MWh) of a period in which the exception applies; the
    #: lead-2 h guard also cancels such a charge above this price
    event_recharge_max_price: float = 350.0
    #: extra cost (S$/MWh charged) of a charge allowed by the exception, for the forecast's
    #: low bias on stress nights (actual minus day-ahead forecast: median +55 to +87 in Aug-Oct)
    event_recharge_hurdle: float = 0.0
    #: event-window bias correction of the planning energy price (:mod:`bessbid.eventbias`):
    #: 'none', or 'residual' = add, in every period of a single event window, the mean
    #: residual (actual - forecast) of the same event bucket (cycle, day of the event,
    #: surge flag, hour block) backcast on the past event days before the fit cut
    event_bias: str = "none"
    #: hour-of-day block of the buckets (h)
    event_bias_hours: float = 3.0
    #: each residual is clipped to +- this before averaging (S$/MWh)
    event_bias_clip: float = 500.0
    #: shrinkage: a bucket's correction is mean * n / (n + shrink), n = residual periods
    event_bias_shrink: float = 0.0
    #: ban charging when the forecast capacity margin is below this (MW)
    guard_margin_mw: float = 300.0
    #: lead-2 h guard: cancel a planned charge if the lead-2 h energy forecast exceeds this
    guard_price: float = 400.0
    #: 'none': day-ahead plan only; 'guard': lead-2 h guards; 'lead2': guards plus a one-step
    #: re-optimisation of T's action on lead-2 h values
    refine: str = "guard"
    #: where the 'lead2' re-optimisation applies: 'all' periods or only calendar 'events'
    lead2_scope: str = "all"
    #: hurdle cost per MWh of energy throughput (discharge + charge), SGD
    hurdle_per_mwh: float = 0.0
    #: average forecast prices over net-demand error nodes
    use_nodes: bool = True
    #: planning grid for Y (MWh)
    y_step: float = 0.5
    #: charge MW granularity
    charge_step_mw: float = 2.0
    #: price of the Regulation band (None: cfg.as_floor_price)
    regulation_price: float | None = None
    #: the forecaster is fitted at 00:00 this many days before the month starts
    plan_lead_days: int = 1
    #: decision time of day D's plan: 'midnight' = 00:00 of D - plan_lead_days;
    #: 'gate' = the gate of D's first period (D 00:00 - gate closure), the latest time
    #: that is legal for every period of D
    plan_time: str = "midnight"
    #: ladder of energy levels cleared with our offer
    levels: tuple = LEVELS
    #: value actions with our own price impact (False: price-taker values at x = 0)
    price_impact: bool = True
    #: largest change of the energy schedule between consecutive periods (MW); None:
    #: ``cfg.bess_ramp_mw``; 0: no limit. The month starts from 0 MW.
    ramp_mw: float | None = None
    # ---- contingency options (config/scenarios/README.md); the defaults change nothing ----
    #: price-responsive energy bands on top of the planned schedule: 'none'; 'tracker': sized
    #: so that every later planned step and the month-end target stay feasible even if every
    #: such band clears (soc.DeviationTracker); 'local': sized only so that the period itself
    #: stays inside the SOC limits on the planned path (for an EMA that clips or rejects
    #: dispatch that would breach SOC)
    pr_bands: str = "none"
    #: size of each extra band (MW), before the capacity rule and the SOC sizing
    pr_mw: float = 10.0
    #: extra discharge band price = T's lead-2 h energy forecast + this (S$/MWh)
    pr_discharge_premium: float = 100.0
    #: extra charge band price = T's lead-2 h energy forecast - this (S$/MWh)
    pr_charge_discount: float = 100.0
    #: where extra bands go: 'idle' (planned 0 MW), 'all' periods, or calendar 'events' only
    pr_periods: str = "idle"
    #: which extra bands: 'both', 'discharge' or 'charge'
    pr_sides: str = "both"
    #: SOC margin (MWh) of the band sizing; None: cfg.soc_margin_mwh
    pr_soc_margin_mwh: float | None = None
    #: fill the headroom the capacity rule leaves after energy and Regulation with a reserve
    #: band at the AS floor price: 'none', 'contingency' or 'primary' (under
    #: capacity_rule = 'physical' this puts reserve on top of charging)
    reserve_fill: str = "none"
    #: the SOC programme counts the reserve that ``reserve_fill`` adds on top of charging
    #: (capacity_rule = 'physical'), at the forecast reserve price at x = 0
    reserve_value: bool = False
    #: Regulation must be sustainable from stored energy for ``regulation_sustain_h`` in both
    #: directions (RC386-style; soc.regulation_cap): 'none'; 'posthoc': plan as usual, then cap
    #: each period's Regulation MW; 'planned': the SOC programme values the capped Regulation
    regulation_soc_rule: str = "none"
    #: hours of full activation the stored energy must sustain (with regulation_soc_rule)
    regulation_sustain_h: float = 0.5

    def __post_init__(self) -> None:
        if self.objective not in ("faq", "legacy"):
            raise ValueError("objective must be 'faq' or 'legacy'")
        if self.p_reg_two_sided != "maxmin":
            try:
                pv = float(self.p_reg_two_sided)
            except (TypeError, ValueError):
                raise ValueError("p_reg_two_sided must be a number in [0, 1] or 'maxmin'") from None
            if not 0.0 <= pv <= 1.0:
                raise ValueError("p_reg_two_sided must be in [0, 1] or 'maxmin'")
        if self.faq_offer not in ("one_sided", "two_sided", "union"):
            raise ValueError("faq_offer must be 'one_sided', 'two_sided' or 'union'")
        if self.faq_stack not in _STACK:
            raise ValueError("faq_stack must be 'contingency', 'primary' or 'none'")
        if self.soc_conventions not in ("auto", "faq", "all"):
            raise ValueError("soc_conventions must be 'auto', 'faq' or 'all'")
        if self.plan_margin_mwh is not None and self.plan_margin_mwh < 0:
            raise ValueError("plan_margin_mwh must be >= 0")
        if self.objective == "faq" and (self.refine == "lead2" or self.pr_bands != "none"
                                        or self.reserve_fill != "none" or self.regulation_soc_rule != "none"):
            raise ValueError("objective='faq' does not support refine='lead2', pr_bands, reserve_fill or "
                             "regulation_soc_rule (pre-FAQ options; use objective='legacy')")
        if self.refine not in ("none", "guard", "lead2"):
            raise ValueError("refine must be 'none', 'guard' or 'lead2'")
        if self.lead2_scope not in ("all", "events"):
            raise ValueError("lead2_scope must be 'all' or 'events'")
        if self.plan_time not in ("midnight", "gate"):
            raise ValueError("plan_time must be 'midnight' or 'gate'")
        if self.ramp_mw is not None and self.ramp_mw < 0:
            raise ValueError("ramp_mw must be >= 0 (0 = no limit)")
        if self.event_recharge not in ("none", "overnight", "overnight_all"):
            raise ValueError("event_recharge must be 'none', 'overnight' or 'overnight_all'")
        if self.event_bias not in ("none", "residual"):
            raise ValueError("event_bias must be 'none' or 'residual'")
        if not (0 < self.event_bias_hours <= 24 and (24.0 / self.event_bias_hours).is_integer()):
            raise ValueError("event_bias_hours must divide 24")
        if self.event_bias_clip <= 0 or self.event_bias_shrink < 0:
            raise ValueError("event_bias_clip must be > 0 and event_bias_shrink >= 0")
        if self.event_recharge_hurdle < 0:
            raise ValueError("event_recharge_hurdle must be >= 0")
        if self.pr_bands not in ("none", "tracker", "local"):
            raise ValueError("pr_bands must be 'none', 'tracker' or 'local'")
        if self.pr_periods not in ("idle", "all", "events"):
            raise ValueError("pr_periods must be 'idle', 'all' or 'events'")
        if self.pr_sides not in ("both", "discharge", "charge"):
            raise ValueError("pr_sides must be 'both', 'discharge' or 'charge'")
        if self.pr_mw < 0 or self.pr_discharge_premium < 0 or self.pr_charge_discount < 0:
            raise ValueError("pr_mw, pr_discharge_premium and pr_charge_discount must be >= 0")
        if self.reserve_fill not in ("none", "contingency", "primary"):
            raise ValueError("reserve_fill must be 'none', 'contingency' or 'primary'")
        if self.regulation_soc_rule not in ("none", "posthoc", "planned"):
            raise ValueError("regulation_soc_rule must be 'none', 'posthoc' or 'planned'")
        if self.regulation_sustain_h <= 0:
            raise ValueError("regulation_sustain_h must be > 0")
        if self.regulation_soc_rule == "planned" and self.refine == "lead2":
            raise ValueError("regulation_soc_rule='planned' does not support refine='lead2'")
        h = tuple(self.event_recharge_hours)
        if len(h) != 2 or not all(0.0 <= float(x) <= 24.0 for x in h):
            raise ValueError("event_recharge_hours must be [start, end] with hours in 0..24")

    @property
    def charge_ban_in_events(self) -> bool:
        """``no_charge_in_events`` resolved: None -> True (legacy) / False (FAQ objective)."""
        if self.no_charge_in_events is None:
            return self.objective == "legacy"
        return bool(self.no_charge_in_events)

    @classmethod
    def from_mapping(cls, d: Mapping[str, Any]) -> "FullParams":
        """FullParams from a ``[strategy.full]`` config table; keys left out keep their
        defaults, unknown keys raise ``ValueError``."""
        return cls(**coerce_fields(cls, d, "[strategy.full]"))


def _event_masks(cal, Ts: pd.DatetimeIndex) -> tuple[np.ndarray, np.ndarray]:
    t = Ts.to_numpy(dtype="datetime64[ns]")
    ev = np.asarray(cal.in_event(t), bool)
    surge = np.asarray(cal.is_surge(t), bool)
    return ev, surge


def _recharge_mask(cal, Ts: pd.DatetimeIndex, p: FullParams) -> np.ndarray:
    """Periods in which the event charging ban may be lifted (``event_recharge``): inside
    an event window of an eligible cycle and inside the night hours. The price condition
    is applied per plan in :func:`_allowed`. Uses only the calendar learned at the fit cut."""
    n = len(Ts)
    if p.event_recharge == "none" or not cal.cycles:
        return np.zeros(n, bool)
    hod = np.asarray(Ts.hour + Ts.minute / 60.0, float)
    lo, hi = (float(x) for x in p.event_recharge_hours)
    night = ((hod >= lo) & (hod < hi)) if lo <= hi else ((hod >= lo) | (hod < hi))
    t = Ts.to_numpy(dtype="datetime64[ns]")
    if p.event_recharge == "overnight_all":
        cyc = np.asarray(cal.in_event(t), bool)
    else:  # 'overnight': the stress cycle only, and no other event at the same time
        stress = cal.surge.cycle if cal.surge is not None else None
        if stress is None:
            return np.zeros(n, bool)
        cyc = np.asarray(cal.cycle(stress).active(t), bool)
        for c in cal.cycles:
            if c.name != stress:
                cyc &= ~np.asarray(c.active(t), bool)
    return night & cyc


def _allowed(grid, ev: np.ndarray, margin: np.ndarray | None, p: FullParams,
             rech: np.ndarray | None = None, price0: np.ndarray | None = None) -> np.ndarray:
    """Allowed actions per period. ``rech``: periods eligible for the event-recharge
    exception (:func:`_recharge_mask`); ``price0``: the plan's forecast energy price at x = 0
    for the same periods (the exception needs it at most ``event_recharge_max_price``)."""
    mw = grid.mw
    n = len(ev)
    A = np.ones((n, grid.n_actions), bool)
    chg = mw < 0
    A[:, chg] = (-mw[chg] <= p.charge_cap_mw + 1e-9)[None, :]  # Eq. (18): charge cap
    if p.charge_ban_in_events:
        ban = np.asarray(ev, bool).copy()
        if rech is not None and price0 is not None:
            # Eq. (19a): overnight recharge exception in cheap night periods
            ban &= ~(np.asarray(rech, bool) & (np.asarray(price0, float) <= p.event_recharge_max_price))
        A[np.ix_(ban, chg)] = False  # Eq. (19): no charging in event windows
    if margin is not None and p.guard_margin_mw is not None:
        A[np.ix_(np.asarray(margin) < p.guard_margin_mw, chg)] = False  # Eq. (19): thin margin
    dis = mw > 0
    cap = np.where(ev, p.event_discharge_cap_mw, p.discharge_cap_mw)
    A[:, dis] = mw[dis][None, :] <= cap[:, None] + 1e-9  # Eq. (18): discharge cap
    return A


def plan_month(month: str, infoset, cfg: Config, params: FullParams | None = None, progress=None,
               forecaster=None, cache: dict | None = None) -> tuple[list[PeriodBid], pd.DataFrame, dict]:
    """Plan a month. Returns (bids, per-period plan frame, info dict).

    ``cache``: optional dict reused across calls with the same month, data, levels and
    node setting (parameter studies); it stores the forecasts and price ladders, which do
    not depend on the other parameters."""
    from .forecast import Forecaster

    p = params or FullParams()
    t0 = time.perf_counter()
    y_, m_ = parse_month(month)
    first = pd.Timestamp(year=y_, month=m_, day=1)
    slots = month_slots(month)
    Ts = pd.DatetimeIndex([s.start for s in slots])
    n = len(Ts)
    cut = first - pd.Timedelta(days=p.plan_lead_days)
    cache = {} if cache is None else cache
    faq = p.objective == "faq"
    if faq and cfg.capacity_rule != "faq":
        raise ValueError("objective='faq' offers reserves on top of charging (FAQ Q11) and needs "
                         "capacity_rule='faq'")
    stack = _STACK[p.faq_stack] if faq else None
    ckey = (month, tuple(p.levels), p.use_nodes, p.plan_lead_days, p.plan_time, p.objective, stack)
    if cache.get("key") not in (None, ckey):
        cache.clear()
    cache["key"] = ckey

    def cached(name, fn):
        if name not in cache:
            cache[name] = fn()
        return cache[name]

    fc = forecaster or cached("fc", lambda: Forecaster(infoset, cfg, nd_history_cap=True).fit(cut))
    vm = ValueModel(fc, cfg, levels=p.levels, reg_price=p.regulation_price,
                    offer_mode="faq" if faq else "strict", stack=stack)
    cfg_full = cfg
    cfg = plan_config(cfg, p)  # the SOC conventions and margin of the plan
    grid = make_action_grid(cfg, max_charge_mw=p.charge_cap_mw,
                            max_discharge_mw=max(p.discharge_cap_mw, p.event_discharge_cap_mw),
                            y_step=p.y_step, charge_step_mw=p.charge_step_mw)
    hurdle = p.hurdle_per_mwh * cfg.period_hours * np.abs(grid.mw)[None, :]
    ramp = cfg.bess_ramp_mw if p.ramp_mw is None else p.ramp_mw
    use_ramp = ramp_active(ramp, cfg)
    R_ok = ramp_ok(grid, ramp if use_ramp else None)  # R_ok[a_prev, a]
    x0 = int(np.argmin(np.abs(vm.levels)))

    reg_planned = p.regulation_soc_rule == "planned"
    if reg_planned:
        # Regulation MW per (start state, action) under the sustainability rule (S7)
        Qreg = _floor_mw(regulation_cap(binding_of_y(grid.y, cfg)[:, None], grid.mw[None, :], cfg,
                                        p.regulation_sustain_h), cfg)

    res_key = {"contingency": "C", "primary": "P"}.get(p.reserve_fill)
    res_planned = p.reserve_value and res_key is not None and cfg.capacity_rule == "physical"
    if res_planned:
        res_mw = np.clip(-grid.mw, 0, None)  # reserve MW freed on the discharge side by charging

    rmodel = FaqReserveModel(grid, cfg, p=p.p_reg_two_sided, offer=p.faq_offer, stack=stack is not None) \
        if faq else None

    def values(lad):
        if faq:
            return _faq_values(lad)
        if res_planned:
            extra = cfg.period_hours * lad[res_key][:, [x0]] * res_mw[None, :]
            return _values(lad) + (extra[:, None, :] if reg_planned else extra)
        return _values(lad)

    def _values(lad):
        if not p.price_impact:
            lad = {k: np.repeat(lad[k][:, [x0]], len(vm.levels), axis=1) for k in ("E", "R")}
        if reg_planned:
            Ex, Rx = action_prices(lad["E"], lad["R"], vm.levels, grid.mw)
            h_ = cfg.period_hours
            return (h_ * (grid.mw[None, :] * Ex))[:, None, :] + h_ * Qreg[None] * Rx[:, None, :] \
                - hurdle[:, None, :]
        return vm.values(lad, grid) - hurdle

    def _faq_values(lad):
        """Eq. (34): energy term (state-free) plus the expected reserve value at each state."""
        if not p.price_impact:
            lad = {k: np.repeat(lad[k][:, [x0]], len(vm.levels), axis=1) for k in ("E", "R", "P", "C")}
        Ex = ladder_prices(lad["E"], vm.levels, grid.mw)
        piR = ladder_prices(lad["R"], vm.levels, grid.mw)
        piK = ladder_prices(lad[stack], vm.levels, grid.mw) if stack else np.zeros_like(piR)
        base = cfg.period_hours * grid.mw[None, :] * Ex - hurdle
        return StageValues(base, piR, piK, rmodel, cfg.period_hours)

    def minus(F, c):
        if isinstance(F, StageValues):
            return StageValues(F.base - c, F.piR, F.piK, F.model, F.h)
        return F - (c[:, None, :] if F.ndim == 3 else c)

    ev, surge = _event_masks(fc.calendar, Ts)
    rech = _recharge_mask(fc.calendar, Ts, p) & ev
    nodes_da = fc.nd.nodes_da if p.use_nodes else None
    nodes_l2 = fc.nd.nodes_lead if p.use_nodes else None

    # ---- event-window bias correction, learned at the fit cut (Eq. (13b)) -----------------
    eb = None
    dE = np.zeros(n)
    if p.event_bias == "residual":
        from .eventbias import fit_event_bias

        eb = cached(("event_bias", p.event_bias_hours, p.event_bias_clip, p.event_bias_shrink),
                    lambda: fit_event_bias(fc, cut, block_hours=p.event_bias_hours, clip=p.event_bias_clip,
                                           shrink=p.event_bias_shrink, nodes=nodes_da))
        dE = eb.delta(fc.calendar, Ts)

    def corrected(lad, rows):
        """The ladder with the bucket correction added to the energy price at every level
        (a new dict; cached ladders are never changed)."""
        d = dE[rows]
        if not np.any(d):
            return lad
        out = dict(lad)
        out["E"] = lad["E"] + d[:, None]  # Eq. (13b)
        return out
    chg_mwh = cfg.period_hours * np.clip(-grid.mw, 0, None)

    def rech_cost(mask):
        """Eq. (13a): hurdle on charging in exception periods (rows of ``mask``)."""
        return p.event_recharge_hurdle * np.asarray(mask, float)[:, None] * chg_mwh[None, :]

    y_term = y_terminal_min(cfg)  # Eq. (20)
    V_term = terminal_values(grid, y_term)

    # ---- month-ahead values: one decision at the first period's gate --------------------
    dec0 = infoset.cutoff(Ts[0])
    inp0 = fc.da_inputs(Ts, dec0)
    lad_ma = cached("lad_ma", lambda: vm.ladder(Ts, dec0, inp0["nd"].to_numpy(), inp0["outage"].to_numpy(),
                                                 kind="month_ahead", nodes=nodes_da,
                                                 inputs_time=inp0["input_time"].to_numpy()))
    lad_ma_c = corrected(lad_ma, np.arange(n))
    F_ma = minus(values(lad_ma_c), rech_cost(rech))
    A_ma = _allowed(grid, ev, lad_ma["margin"], p, rech, lad_ma_c["E"][:, x0])
    days = sorted(set(Ts.normalize()))
    day_idx = [np.where(Ts.normalize() == D)[0] for D in days]
    if use_ramp:
        # only the values at the day boundaries are needed: V_ma[t][s, a_prev]
        V_ma, _ = dp_backward_ramp(F_ma, grid, A_ma, V_term, ramp, keep=[ix[-1] + 1 for ix in day_idx],
                                   policy=False)
    else:
        V_ma, _ = dp_backward(F_ma, grid, A_ma, V_term)
    if progress:
        progress(f"month-ahead values done ({time.perf_counter() - t0:.1f}s)")

    # ---- lead-2 h inputs for the guards (each period at its own gate) -------------------
    l2 = None
    lad_l2 = None
    if p.refine in ("guard", "lead2"):
        l2 = cached("l2", lambda: fc.lead2_many(Ts))
        if p.refine == "lead2":
            il2 = np.arange(n) if p.lead2_scope == "all" else np.where(ev)[0]
            decs = [infoset.cutoff(T) for T in Ts[il2]]
            lad_l2 = cached(("lad_l2", p.lead2_scope), lambda: vm.ladder(
                Ts[il2], decs, l2["nd"].to_numpy()[il2], l2["outage"].to_numpy()[il2], kind="lead2", nodes=nodes_l2,
                inputs_time=pd.to_datetime(l2["issue_time"]).to_numpy()[il2]))
            F_l2 = np.full((n, grid.n_actions), np.nan)
            if len(il2):
                F_l2[il2] = minus(values(corrected(lad_l2, il2)), rech_cost(rech[il2]))
        if progress:
            progress(f"lead-2h forecasts done ({time.perf_counter() - t0:.1f}s)")

    # ---- daily plans ---------------------------------------------------------------------
    s = grid.nearest_state(cfg.initial_soc_mwh)
    if abs(grid.y[s] - cfg.initial_soc_mwh) > 1e-9:
        raise ValueError("initial SOC must lie on the planning grid; change y_step")
    zero = int(np.where(grid.mw == 0)[0][0])
    a_prev = zero  # Eq. (17): the month starts from an idle energy schedule (x_0 = 0)
    acts = np.zeros(n, dtype=int)
    Y = np.zeros(n)
    tag = np.empty(n, dtype=object)
    da_E = np.zeros(n)
    da_R = np.zeros(n)
    da_margin = np.zeros(n)
    planned = np.zeros(n)
    s_start = np.zeros(n, dtype=int)  # state index at the start of each period
    r_first = np.ones(n, bool)  # Regulation is the dearer reserve at the action (day-ahead prices)
    warnings_: list[str] = []
    cols = np.arange(grid.n_actions)

    def nxt_value(V, k, st):
        """Value-to-go after period k for each action (landing states ``st``, any index)."""
        stc = np.clip(st, 0, grid.n_states - 1)
        v = V[k + 1][stc, cols] if use_ramp else V[k + 1][stc]
        return np.where((st >= 0) & (st < grid.n_states), v, NEG)

    for D, idx in zip(days, day_idx):
        TD = Ts[idx]
        if p.plan_time == "gate":
            dec = max(infoset.cutoff(D), cut)
        else:
            dec = max(D - pd.Timedelta(days=p.plan_lead_days), cut)
        inp = fc.da_inputs(TD, dec)
        lad = cached(("lad_da", D), lambda: vm.ladder(TD, dec, inp["nd"].to_numpy(), inp["outage"].to_numpy(),
                                                       kind="day_ahead", nodes=nodes_da,
                                                       inputs_time=inp["input_time"].to_numpy()))
        lad_c = corrected(lad, idx)
        F = minus(values(lad_c), rech_cost(rech[idx]))
        A = _allowed(grid, ev[idx], lad["margin"], p, rech[idx], lad_c["E"][:, x0])
        V_end = V_ma[idx[-1] + 1]  # Eq. (22): month-ahead continuation value

        def solve(V_end):
            if use_ramp:
                return dp_backward_ramp(F, grid, A, V_end, ramp)
            return dp_backward(F, grid, A, V_end)

        V, pol = solve(V_end)
        if (V[0][s, a_prev] if use_ramp else V[0][s]) <= NEG / 2:
            # the month-ahead target is out of reach (e.g. today's bans differ): plan to the
            # nearest reachable state instead of giving up
            V, pol = solve(soften_end_values(V_end, grid))
            warnings_.append(f"{D.date()}: month-ahead SOC target unreachable from Y={grid.y[s]}; "
                             "planned to the nearest reachable state")
        for k, i in enumerate(idx):
            a = int(pol[k, s, a_prev]) if use_ramp else int(pol[k, s])
            planned[i] = grid.mw[a]
            tg = "plan"
            st = s + grid.steps
            if p.refine == "lead2" and (p.lead2_scope == "all" or ev[i]):
                # one-step re-optimisation on T's lead-2 h values, DA continuation value
                ok = A[k] & R_ok[a_prev]
                cand = np.where(ok, F_l2[i] + nxt_value(V, k, st), NEG)
                a2 = int(cand.argmax())
                if a2 != a and cand[a2] > NEG / 2:
                    a, tg = a2, "lead2"
            if l2 is not None and grid.mw[a] < 0:
                r = l2.loc[Ts[i]]
                margin_l2 = float(np.sum(fc.stacks.nom)) - float(r.nd_eff) - float(r.req_P + r.req_C + r.req_R)
                short = float(r.sP + r.sC + r.sR)
                gp = min(p.guard_price, p.event_recharge_max_price) if (ev[i] and rech[i]) else p.guard_price
                if margin_l2 < p.guard_margin_mw or float(r.E) + dE[i] > gp or short > 1e-6:
                    # cancel the charge, or cut it as far as the ramp limit and the month-end
                    # SOC target still allow (the least charging such action)
                    # Eq. (23)
                    ok = (grid.mw <= 0) & (grid.mw >= grid.mw[a]) & R_ok[a_prev] & (nxt_value(V, k, st) > NEG / 2)
                    ok[a] = False
                    if ok.any():
                        a = int(np.flatnonzero(ok)[np.argmax(grid.mw[ok])])
                        tg = "guard"
                    else:
                        tg = "guard_blocked"
            acts[i] = a
            s_start[i] = s
            if faq:
                r_first[i] = bool(F.piR[k, a] >= F.piK[k, a])
            s = s + int(grid.steps[a])
            a_prev = a
            Y[i] = grid.y[s]
            tag[i] = tg
            da_E[i] = lad["E"][k, x0]
            da_R[i] = lad["R"][k, x0]
            da_margin[i] = lad["margin"][k]
        if progress and D.day % 5 == 0:
            progress(f"planned through {D.date()} ({time.perf_counter() - t0:.1f}s)")

    _check_gates(infoset)
    mw = grid.mw[acts]
    dis = np.clip(mw, 0, None)
    chg = np.clip(-mw, 0, None)
    chk = check_soc(dis, chg, cfg, margin=0.0, terminal_mwh=cfg.terminal_soc_frac * cfg.energy_mwh)
    if not chk.ok:
        bounds = check_soc(dis, chg, cfg, margin=0.0)
        if not bounds.ok:  # cannot happen on the planning grid; never write such bids
            raise RuntimeError(f"planned SOC breaks a limit: {chk.to_dict()}")
        warnings_.append(f"month-end SOC target missed: final SOC {chk.final_min:.1f} MWh "
                         f"< {cfg.terminal_soc_frac * cfg.energy_mwh:.1f} MWh")
    steps_mw = np.abs(np.diff(np.concatenate([[0.0], grid.mw[acts]])))
    if use_ramp and steps_mw.max() > ramp + 1e-6:
        raise RuntimeError(f"planned energy schedule breaks the ramp limit {ramp} MW: {steps_mw.max():.1f}")
    Yc = plan_coord(dis, chg, cfg)
    if np.max(np.abs(Yc - Y)) > 1e-6:
        raise RuntimeError("planned Y path does not match the bid quantities")

    # ---- diagnostics (reported, never change a bid) ---------------------------------------
    from .checks import calendar_consistency

    cal_check = calendar_consistency(fc, Ts)
    if not cal_check["ok"]:
        warnings_.extend(f"calendar check: {m}" for m in cal_check["messages"])

    overlay = None
    faq_cols = None
    if faq:
        bids, faq_cols = _faq_bids(slots, mw, s_start, acts, r_first, ev, rmodel, cfg_full, p, tag)
    elif uses_overlay(p):
        fcE = da_E if l2 is None else l2["E"].reindex(Ts).to_numpy(float)
        bids, overlay = _overlay_bids(slots, mw, binding_of_y(Y, cfg), ev, fcE, cfg, p, tag)
    else:
        bids = []
        for i, sl in enumerate(slots):
            x = float(mw[i])
            layer = "regulation" if x == 0 else ("event" if ev[i] else "energy")
            bids.append(energy_fixed(sl.date, sl.period, x, cfg_full, regulation_mw=cfg.power_mw - abs(x),
                                     tag=f"full:{layer}:{tag[i]}") if x != 0 else  # Eq. (12)
                        _reg_only(sl, cfg_full, p))
    frame = pd.DataFrame({"ts": Ts, "date": [s_.date for s_ in slots], "period": [s_.period for s_ in slots]})
    frame["energy_mw"] = mw
    frame["planned_mw"] = planned
    frame["regulation_mw"] = cfg.power_mw - np.abs(mw) if overlay is None else overlay.pop("regulation_mw")
    for extra in (overlay, faq_cols):
        if extra is not None:
            for k, v in extra.items():
                frame[k] = v
    frame["source"] = tag
    frame["event"] = ev
    frame["surge"] = surge
    frame["event_recharge_ok"] = rech
    frame["soc_binding"] = binding_of_y(Y, cfg)
    frame["soc_faq"] = faq_soc_of_y(Y, cfg)
    for conv, path in soc_paths(dis, chg, cfg_full).items():
        frame[f"soc_c{conv[0]:.4f}_d{conv[1]:.4f}"] = path
    frame["fc_day_ahead_E"] = da_E
    frame["fc_day_ahead_R"] = da_R
    frame["fc_day_ahead_margin"] = da_margin
    frame["fc_month_ahead_E"] = lad_ma["E"][:, int(np.argmin(np.abs(vm.levels)))]
    if eb is not None:  # the forecast columns stay uncorrected; this is the correction added
        frame["fc_event_bias_E"] = dE
    if l2 is not None:
        frame["fc_lead2_E"] = l2["E"].reindex(Ts).to_numpy()
        frame["fc_lead2_R"] = l2["R"].reindex(Ts).to_numpy()
        frame["fc_lead2_issue_time"] = l2["issue_time"].reindex(Ts).to_numpy()
    info = {
        "params": {k: (list(v) if isinstance(v, tuple) else v) for k, v in asdict(p).items()},
        "fit_cut": str(cut),
        "solves": vm.n_solves,
        "soc_check": chk.to_dict(),
        "energy_periods": int((mw != 0).sum()),
        "discharge_mwh": float(dis.sum() * cfg.period_hours),
        "charge_mwh": float(chg.sum() * cfg.period_hours),
        "guarded_periods": int((tag == "guard").sum()),
        "event_charge_periods": int(((mw < 0) & ev).sum()),
        "event_charge_mwh": float(chg[ev].sum() * cfg.period_hours),
        "guard_blocked_periods": int((tag == "guard_blocked").sum()),
        "ramp_mw": float(ramp) if use_ramp else None,
        # "offer" is the effective offer mode (rmodel.offer): 'two_sided' under p = 'maxmin',
        # whatever faq_offer says; "offer_param" is the faq_offer parameter as set.
        **({"faq": {"p_reg_two_sided": p.p_reg_two_sided, "offer": rmodel.offer,
                    "offer_param": p.faq_offer, "stack": p.faq_stack,
                    "soc_margin_mwh": cfg.soc_margin_mwh,
                    "conventions": [list(c) for c in cfg.efficiency_conventions],
                    "soc_start_min": float(faq_cols["soc_faq_start"].min()),
                    "soc_start_mean": float(faq_cols["soc_faq_start"].mean()),
                    "regulation_mwh": float(faq_cols["regulation_mw"].sum() * cfg.period_hours),
                    "stack_mwh": float(faq_cols["stack_mw"].sum() * cfg.period_hours)}}
           if faq else {}),
        "max_ramp_mw": float(steps_mw.max()),
        "warnings": warnings_,
        "calendar_check": cal_check,
        **({"event_bias": {**eb.to_dict(), "corrected_periods": int(np.count_nonzero(dE)),
                           "mean_correction": float(dE[dE != 0].mean()) if np.any(dE) else 0.0}}
           if eb is not None else {}),
        "runtime_s": time.perf_counter() - t0,
    }
    if overlay is not None:
        info["overlay"] = {
            "pr_dis_periods": int((frame["pr_dis_mw"] > 0).sum()),
            "pr_chg_periods": int((frame["pr_chg_mw"] > 0).sum()),
            "pr_dis_mw_mean": float(frame["pr_dis_mw"].mean()),
            "pr_chg_mw_mean": float(frame["pr_chg_mw"].mean()),
            "reserve_fill_mwh": float(frame["reserve_mw"].sum() * cfg.period_hours),
            "regulation_mwh": float(frame["regulation_mw"].sum() * cfg.period_hours),
        }
    return bids, frame, info


def plan_config(cfg: Config, p: FullParams) -> Config:
    """The Config the plan keeps its SOC limits under: the square-root convention only (FAQ
    Q7) when ``p.soc_conventions`` is 'faq' (or 'auto' with the FAQ objective), and, with the
    FAQ objective, the plan's SOC margin ``p.plan_margin_mwh``."""
    conv = p.soc_conventions if p.soc_conventions != "auto" else ("faq" if p.objective == "faq" else "all")
    out = cfg
    if conv == "faq":
        e = float(np.sqrt(cfg.round_trip_eff))
        out = out.replace(efficiency_conventions=((e, e),))
    if p.plan_margin_mwh is not None and p.objective == "faq":
        out = out.replace(soc_margin_mwh=float(p.plan_margin_mwh))
    return out


def _faq_bids(slots, mw: np.ndarray, s_start: np.ndarray, acts: np.ndarray, r_first: np.ndarray, ev: np.ndarray,
              model: FaqReserveModel, cfg: Config, p: FullParams, tag) -> tuple[list[PeriodBid], dict]:
    """Bids of the FAQ objective: the planned always-clearing energy ``mw``, Regulation and
    the stacked reserve as offered by ``model`` at each period's start state and action
    (Eq. (33)), at the AS floor price; MW rounded toward zero, so every offer stays inside the
    rows it was sized for. Also the per-period columns of the plan frame: the offers, the
    start-of-period SOC (sqrt convention) and the MW each reading is expected to schedule."""
    n = len(slots)
    reg_price = cfg.as_floor_price if p.regulation_price is None else p.regulation_price
    key = {"contingency": "contingency", "primary": "primary"}.get(p.faq_stack)
    cols = {k: np.zeros(n) for k in ("regulation_mw", "stack_mw", "soc_faq_start", "exp_R_one_sided",
                                     "exp_K_one_sided", "exp_R_two_sided", "exp_K_two_sided")}
    bids = []
    for i, sl in enumerate(slots):
        x = float(mw[i])
        t = model.lookup(int(s_start[i]), int(acts[i]), bool(r_first[i]))
        reg = round_mw(t["oR"], cfg.mw_resolution)
        stk = round_mw(t["oK"], cfg.mw_resolution) if key else 0.0
        energy = [(cfg.discharge_floor_price, x)] if x > 0 else [(cfg.charge_cap_price, x)] if x < 0 else []
        kw = {key: [(cfg.as_floor_price, stk)]} if (key and stk > 0) else {}
        layer = "regulation" if x == 0 else ("event" if ev[i] else "energy")
        bids.append(make_period_bid(sl.date, sl.period, cfg, energy=energy,  # Eq. (12f)
                                    regulation=[(reg_price, reg)] if reg > 0 else (),
                                    tag=f"full:{layer}:{tag[i]}", **kw))
        cols["regulation_mw"][i], cols["stack_mw"][i] = reg, stk
        cols["soc_faq_start"][i] = model.soc[int(s_start[i])]
        cols["exp_R_one_sided"][i], cols["exp_K_one_sided"][i] = t["R1"], t["K1"]
        cols["exp_R_two_sided"][i], cols["exp_K_two_sided"][i] = t["R2"], t["K2"]
    cols["r_first"] = np.asarray(r_first, bool)
    return bids, cols


def uses_overlay(p: FullParams) -> bool:
    """True if any contingency option changes the bids beyond the plain fixed schedule."""
    return p.pr_bands != "none" or p.reserve_fill != "none" or p.regulation_soc_rule != "none"


def baseline_regulation_mw(cfg: Config, p: FullParams) -> float | None:
    """Regulation MW of the Regulation-only baseline under the same assumptions: None (the
    full rating) unless the Regulation sustainability rule is on, in which case the MW that
    the initial SOC sustains with no energy schedule."""
    if p.regulation_soc_rule == "none":
        return None
    return float(_floor_mw(regulation_cap(cfg.initial_soc_mwh, 0.0, cfg, p.regulation_sustain_h), cfg))


def _floor_mw(x, cfg: Config):
    r = cfg.mw_resolution
    return np.floor(np.asarray(x, float) / r + 1e-9) * r


def _overlay_bids(slots, mw: np.ndarray, Y: np.ndarray, ev: np.ndarray, fcE: np.ndarray, cfg: Config,
                  p: FullParams, tag) -> tuple[list[PeriodBid], dict]:
    """Bids for the contingency options: the planned always-clearing schedule ``mw``, plus
    optional price-responsive bands (``pr_bands``), Regulation capped by the sustainability
    rule (``regulation_soc_rule``) and a reserve band in the headroom the capacity rule leaves
    (``reserve_fill``). ``Y``: planned binding SOC at the end of each period; ``fcE``: the
    energy forecast behind the band prices (T's lead-2 h value, legal at T's gate)."""
    n = len(slots)
    P, h, rte = cfg.power_mw, cfg.period_hours, cfg.round_trip_eff
    s0 = cfg.initial_soc_mwh
    y_start = np.concatenate([[s0], Y[:-1]])
    dis = np.clip(mw, 0, None)
    chg = np.clip(-mw, 0, None)
    tracker = DeviationTracker(net_stored(dis, chg, cfg), cfg, margin=p.pr_soc_margin_mwh) \
        if p.pr_bands == "tracker" else None
    m = cfg.soc_margin_mwh if p.pr_soc_margin_mwh is None else p.pr_soc_margin_mwh
    ec_hi = max(c for c, _ in cfg.efficiency_conventions)
    out = {k: np.zeros(n) for k in ("regulation_mw", "pr_dis_mw", "pr_chg_mw", "reserve_mw")}
    out["pr_dis_price"] = np.full(n, np.nan)
    out["pr_chg_price"] = np.full(n, np.nan)
    reg_price = cfg.as_floor_price if p.regulation_price is None else p.regulation_price
    bids = []
    for i, sl in enumerate(slots):
        x = float(mw[i])
        qd = qc = 0.0
        pd_ = pc_ = None
        where = {"idle": x == 0, "all": True, "events": bool(ev[i])}[p.pr_periods]
        if p.pr_bands != "none" and where and np.isfinite(fcE[i]):
            if p.pr_sides in ("both", "discharge") and x >= 0:
                pd_ = round(min(max(fcE[i] + p.pr_discharge_premium, cfg.discharge_floor_price + 0.01),
                                cfg.offer_price_max), 2)
                if pd_ > cfg.discharge_floor_price:
                    qd = min(p.pr_mw, P - abs(x))
                else:
                    pd_ = None
            if p.pr_sides in ("both", "charge") and x <= 0:
                pc_ = round(max(min(fcE[i] - p.pr_charge_discount, cfg.charge_cap_price - 0.01),
                                cfg.offer_price_min), 2)
                if pc_ >= cfg.charge_cap_price or (pd_ is not None and pc_ >= pd_):
                    pc_ = None
                else:
                    qc = min(p.pr_mw, P - abs(x))
            if tracker is not None:
                qd = min(qd, tracker.max_discharge(i))
                qc = min(qc, tracker.max_charge(i))
            else:  # 'local': this period stays inside the limits on the planned path
                qd = min(qd, max(0.0, (Y[i] - cfg.soc_min_mwh - m) * rte / (h * ec_hi)))
                qc = min(qc, max(0.0, (cfg.soc_max_mwh - m - Y[i]) / (h * ec_hi)))
            qd, qc = round_mw(qd, cfg.mw_resolution), round_mw(qc, cfg.mw_resolution)
            # the capacity rule decides how much Regulation the extra bands displace
            if cfg.capacity_rule == "strict":
                room = P - abs(x)
                qd = min(qd, room)
                qc = min(qc, room - qd)
            if tracker is not None:
                tracker.step(i, qd, qc)
        d_tot, c_tot = dis[i] + qd, chg[i] + qc
        if cfg.capacity_rule == "strict":
            reg = P - (d_tot + c_tot)
        else:  # max_side and physical: the larger side
            reg = P - max(d_tot, c_tot)
        if p.regulation_soc_rule != "none":
            reg = min(reg, float(regulation_cap(y_start[i], x, cfg, p.regulation_sustain_h)))
        reg = round_mw(max(reg, 0.0), cfg.mw_resolution)
        energy = []
        if x > 0:
            energy.append((cfg.discharge_floor_price, x))
        elif x < 0:
            energy.append((cfg.charge_cap_price, x))
        if qd > 0:
            energy.append((pd_, qd))
        if qc > 0:
            energy.append((pc_, -qc))
        pb = make_period_bid(sl.date, sl.period, cfg, energy=energy,
                             regulation=[(reg_price, reg)] if reg > 0 else ())
        res = 0.0
        if p.reserve_fill != "none":
            if cfg.capacity_rule == "physical":
                res = P - d_tot - reg  # only the discharge-side row holds Primary/Contingency
            else:
                res = P - offered_capacity(pb, cfg.capacity_rule)
            if p.regulation_soc_rule != "none":  # an up-reserve must be sustainable too
                res = min(res, _up_room(y_start[i], x + reg, cfg, p.regulation_sustain_h))
            res = round_mw(max(res, 0.0), cfg.mw_resolution)
        if res > 0:
            kw = {p.reserve_fill: [(cfg.as_floor_price, res)]}
            pb = make_period_bid(sl.date, sl.period, cfg, energy=energy,
                                 regulation=[(reg_price, reg)] if reg > 0 else (), **kw)
        layer = "regulation" if x == 0 else ("event" if ev[i] else "energy")
        bids.append(PeriodBid(pb.date, pb.period, pb.energy, pb.primary, pb.contingency, pb.regulation,
                              tag=f"full:{layer}:{tag[i]}"))
        out["regulation_mw"][i] = reg
        out["pr_dis_mw"][i], out["pr_chg_mw"][i], out["reserve_mw"][i] = qd, qc, res
        if qd > 0:
            out["pr_dis_price"][i] = pd_
        if qc > 0:
            out["pr_chg_price"][i] = pc_
    return bids, out


def _up_room(y_start: float, out_mw: float, cfg: Config, hours: float) -> float:
    """Extra up-reserve MW sustainable for ``hours`` on top of output ``out_mw`` (MW, +
    discharge), under every convention."""
    n = (y_start - cfg.initial_soc_mwh) / max(c for c, _ in cfg.efficiency_conventions)
    room = np.inf
    for ec, ed in cfg.efficiency_conventions:
        soc = cfg.initial_soc_mwh + ec * n
        room = min(room, (soc - cfg.soc_min_mwh) * ed / hours - out_mw)
    return max(0.0, float(room))


def _check_gates(infoset) -> None:
    """Every planner value used for period T was computed at a decision time no later than
    T's gate (``T - gate_closure_min``), and from data available at that decision time."""
    from .infoset import LeakError

    bad = [e for e in infoset.audit if e.accessor.startswith("planner.") and e.for_period is not None
           and (e.decision_time > infoset.cutoff(e.for_period) or not e.ok)]
    if bad:
        raise LeakError(f"{len(bad)} planner values computed after their period's gate: {bad[:3]}")


def _reg_only(sl, cfg: Config, p: FullParams) -> PeriodBid:
    from .bids import regulation_only

    return regulation_only(sl.date, sl.period, cfg, price=p.regulation_price, tag="full:regulation")


@dataclass
class FullStrategy:
    name: str = "full"
    needs_data: bool = True
    params: FullParams = field(default_factory=FullParams)
    progress: object = None
    #: per-period plan of the last ``generate`` call (planned dispatch, SOC, forecasts)
    plan_frame: pd.DataFrame | None = None
    plan_info: dict | None = None

    @classmethod
    def from_options(cls, options: Mapping[str, Any], **kwargs) -> "FullStrategy":
        """The strategy with the parameters of a ``[strategy.full]`` config table."""
        return cls(params=FullParams.from_mapping(options), **kwargs)

    def generate(self, month: str, infoset, cfg: Config) -> list[PeriodBid]:
        if infoset is None:
            raise ValueError("the full strategy needs market data (an InfoSet)")
        bids, frame, info = plan_month(month, infoset, cfg, self.params, progress=self.progress)
        self.plan_frame, self.plan_info = frame, info
        return bids
