"""Energy-overlay planner: values of always-clearing energy actions and an SOC dynamic programme.

Two pieces:

:class:`ValueModel`
    For a period T, a decision time and forecast inputs (net demand, expected outage), it
    clears the *forecast* stack with our own offer inside the clearing LP for a ladder of
    signed energy levels x (MW, + = discharge) and Regulation ``power - |x|`` at the AS floor
    price, and records the energy and regulation prices. So the value of an action already
    contains our price impact (price-maker view):

        F_T(x) = h * (x * E_T(x) + (power - |x|) * R_T(x))

    Between ladder levels E and R are interpolated linearly.

:func:`dp_plan`
    A dynamic programme over the binding SOC variable ``Y`` (see :mod:`bessbid.soc`; Y in
    [lo, hi] is exactly "feasible under every efficiency convention"). Actions are SOC steps
    on a 0.5 MWh grid whose MW are exact multiples of the MW resolution (for the default
    BESS: charge in 2 MW steps, discharge in 1.7 MW steps), so a planned path is reproduced
    exactly by the bid quantities. Banned actions are masked per period; a terminal value
    (or terminal minimum Y) closes the horizon.

:func:`dp_backward_ramp`
    The same programme with a ramp limit on the BESS energy schedule (RC383 D.19.1.1A /
    D.19.1.2A): ``|x(t) - x(t-1)| <= ramp_mw``. The state is (Y, previous action).

The planner only ever sees forecast values that the caller computed at a legal decision
time; it has no data access of its own. Equation numbers refer to ``docs/formulation.md``.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .config import Config
from .engine import BessOffer, ClearingEngine, PeriodStack
from .soc import faq_soc_of_y, y_bounds

__all__ = [
    "LEVELS",
    "ActionGrid",
    "make_action_grid",
    "ValueModel",
    "action_values",
    "action_prices",
    "dp_backward",
    "dp_backward_ramp",
    "dp_forward",
    "dp_forward_ramp",
    "ramp_ok",
    "ramp_active",
    "soften_end_values",
    "dp_plan",
    "NEG",
    "terminal_values",
    "ladder_prices",
    "FaqReserveModel",
    "StageValues",
    "allocate",
]

#: Default signed energy ladder (MW) at which the forecast market is cleared with our offer.
LEVELS = (-100.0, -75.0, -50.0, -35.0, -20.0, -10.0, 0.0, 10.0, 20.0, 35.0, 50.0, 75.0, 100.0)
NEG = -1e15


# --------------------------------------------------------------------------------------
# Action grid
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ActionGrid:
    """Energy actions as exact SOC steps.

    ``mw``: signed MW (+ discharge, - charge), index 0 is idle. ``steps``: change of Y in grid
    units. ``y``: the Y grid (MWh). ``y_step``: grid spacing."""

    mw: np.ndarray
    steps: np.ndarray
    y: np.ndarray
    y_step: float

    @property
    def n_actions(self) -> int:
        return len(self.mw)

    @property
    def n_states(self) -> int:
        return len(self.y)

    def state_of(self, y: float) -> int:
        """Grid index of Y (must be on the grid to 1e-6)."""
        i = int(round((y - self.y[0]) / self.y_step))
        if not 0 <= i < len(self.y) or abs(self.y[i] - y) > 1e-6:
            raise ValueError(f"Y={y} is not on the planning grid [{self.y[0]}, {self.y[-1]}] / {self.y_step}")
        return i

    def nearest_state(self, y: float, side: str = "inside") -> int:
        i = (y - self.y[0]) / self.y_step
        j = int(np.floor(i + 1e-9)) if side == "down" else int(np.ceil(i - 1e-9)) if side == "up" else int(round(i))
        return int(np.clip(j, 0, len(self.y) - 1))

    def dy(self, a) -> np.ndarray:
        return np.asarray(self.steps)[a] * self.y_step


def _quantum(unit_mw: float, res: float, kmax: int = 200) -> int:
    """Smallest k with k * unit_mw on the MW resolution grid (1 if none up to kmax)."""
    for k in range(1, kmax + 1):
        v = k * unit_mw / res
        if abs(v - round(v)) < 1e-7:
            return k
    return 1


def make_action_grid(cfg: Config, max_charge_mw: float | None = None, max_discharge_mw: float | None = None,
                     y_step: float = 0.5, charge_step_mw: float | None = None,
                     margin: float | None = None) -> ActionGrid:
    """Grid of exact actions on the planning coordinate Y = s0 + N (:func:`bessbid.soc.plan_coord`).
    Charge MW per Y step is ``y_step / h``, discharge MW per Y step ``y_step * rte / h``;
    steps are grouped so that the MW land on ``cfg.mw_resolution`` (and on ``charge_step_mw``
    for charging, if given). The Y grid holds s0 and spans the allowed range (Eq. (16))."""
    h, rte, res = cfg.period_hours, cfg.round_trip_eff, cfg.mw_resolution
    max_c = cfg.power_mw if max_charge_mw is None else max_charge_mw
    max_d = cfg.power_mw if max_discharge_mw is None else max_discharge_mw
    c_unit = y_step / h  # MW per Y step when charging (Eq. (14)-(15): Y = s0 + N)
    d_unit = y_step * rte / h  # MW per Y step when discharging
    kc = _quantum(c_unit, res)
    if charge_step_mw:
        kc = max(kc, int(round(charge_step_mw / c_unit)))
    kd = _quantum(d_unit, res)
    mw, steps = [0.0], [0]
    k = kc
    while k * c_unit <= max_c + 1e-9:
        mw.append(-round(k * c_unit, 6))
        steps.append(k)
        k += kc
    k = kd
    while k * d_unit <= max_d + 1e-9:
        mw.append(round(k * d_unit, 6))
        steps.append(-k)
        k += kd
    lo, hi = y_bounds(cfg, margin)  # Eq. (16): the grid spans the allowed Y range, through s0
    s0 = cfg.initial_soc_mwh
    k_lo = int(np.ceil((lo - s0) / y_step - 1e-9))
    k_hi = int(np.floor((hi - s0) / y_step + 1e-9))
    y = s0 + y_step * np.arange(k_lo, k_hi + 1)
    return ActionGrid(np.array(mw), np.array(steps, dtype=int), y, y_step)


# --------------------------------------------------------------------------------------
# Values
# --------------------------------------------------------------------------------------


def action_prices(E: np.ndarray, R: np.ndarray, levels, mw: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Ladder prices interpolated at the actions: (Ex, Rx), each (n_periods, n_actions)."""
    lv = np.asarray(levels, float)
    x = np.asarray(mw, float)
    E = np.atleast_2d(np.asarray(E, float))
    R = np.atleast_2d(np.asarray(R, float))
    return np.stack([np.interp(x, lv, e) for e in E]), np.stack([np.interp(x, lv, r) for r in R])


def action_values(E: np.ndarray, R: np.ndarray, levels, mw: np.ndarray, cfg: Config,
                  reg_mw: np.ndarray | None = None) -> np.ndarray:
    """F (n_periods, n_actions) from ladder prices ``E``, ``R`` (n_periods, n_levels).

    Regulation offered with an action of x MW is ``power - |x|`` (strict capacity rule) unless
    ``reg_mw`` is given."""
    lv = np.asarray(levels, float)
    E = np.atleast_2d(np.asarray(E, float))
    R = np.atleast_2d(np.asarray(R, float))
    x = np.asarray(mw, float)
    Ex = np.stack([np.interp(x, lv, e) for e in E])
    Rx = np.stack([np.interp(x, lv, r) for r in R])
    q = cfg.power_mw - np.abs(x) if reg_mw is None else np.asarray(reg_mw, float)  # Eq. (12) with equality
    return cfg.period_hours * (x[None, :] * Ex + q[None, :] * Rx)  # Eq. (13)


class ValueModel:
    """Forecast market prices as a function of our own energy action.

    ``forecaster``: a fitted :class:`bessbid.forecast.Forecaster`. Every call states its
    decision time; the forecast stacks are built with that decision time (the stack model
    enforces the publication cut) and an audit entry is recorded."""

    def __init__(self, forecaster, cfg: Config | None = None, levels=LEVELS, reg_price: float | None = None,
                 offer_mode: str = "strict", stack: str | None = None):
        self.fc = forecaster
        self.cfg = cfg or forecaster.cfg
        self.levels = np.asarray(levels, float)
        if 0.0 not in set(self.levels.tolist()):
            raise ValueError("levels must contain 0")
        if offer_mode not in ("strict", "faq"):
            raise ValueError("offer_mode must be 'strict' or 'faq'")
        if stack not in (None, "P", "C"):
            raise ValueError("stack must be None, 'P' or 'C'")
        self.reg_price = self.cfg.as_floor_price if reg_price is None else reg_price
        #: 'strict': energy x plus Regulation 100 - |x|; 'faq': Regulation min(100, 100 - x)
        #: and, while charging, the stacked reserve ``stack`` = |x| (FAQ Q11/Q12, Eq. (32))
        self.offer_mode = offer_mode
        self.stack = stack
        self.engine = ClearingEngine(self.cfg, warm_start=False)
        self.n_solves = 0

    def _offer(self, x: float) -> BessOffer:
        cfg = self.cfg
        if x > 0:
            e = ((cfg.discharge_floor_price, float(x)),)
        elif x < 0:
            e = ((cfg.charge_cap_price, float(x)),)
        else:
            e = ()
        if self.offer_mode == "strict":
            q = cfg.power_mw - abs(x)
            r = ((self.reg_price, q),) if q > 0 else ()
            return BessOffer(energy=e, regulation=r)
        q = min(cfg.power_mw, cfg.power_mw - x)
        r = ((self.reg_price, q),) if q > 0 else ()
        k = ((cfg.as_floor_price, -float(x)),) if (x < 0 and self.stack) else ()
        return BessOffer(energy=e, regulation=r, primary=k if self.stack == "P" else (),
                         contingency=k if self.stack == "C" else ())

    def ladder(self, Ts, decision_times, nd, outage, kind: str = "plan", nodes=None,
               inputs_time=None) -> dict:
        """Clear every T in ``Ts`` at each ladder level. ``decision_times``: one timestamp or
        one per T. ``nodes``: net-demand forecast-error nodes (forecast - actual, MW); the
        prices are then the equally weighted mean over ``nd - node``, which turns the step
        function of a single merit order into an expected price curve. Returns dict of
        (n, n_levels) arrays E, P, C, R, short (mean reserve shortfall MW) plus the margin
        ``nominal capacity - (nd + outage) - requirements``.

        ``inputs_time``: per T, the latest data time behind ``nd`` and ``outage`` (e.g. the
        issue time of T's own pre-dispatch vintage; NaT if none). The audit entry of each T
        records the later of that and the newest stack time, so an input that was not yet
        available at the decision time raises :class:`bessbid.infoset.LeakError`."""
        nodes = np.zeros(1) if nodes is None else np.asarray(nodes, float)
        Ts = pd.DatetimeIndex(Ts)
        n, L = len(Ts), len(self.levels)
        decs = [pd.Timestamp(decision_times)] * n if not isinstance(decision_times, (list, tuple, np.ndarray, pd.Index)) \
            else [pd.Timestamp(d) for d in decision_times]
        nd = np.asarray(nd, float)
        outage = np.asarray(outage, float)
        if inputs_time is None:
            itimes = [None] * n
        else:
            itimes = [None if pd.isna(x) else pd.Timestamp(x) for x in pd.DatetimeIndex(np.asarray(inputs_time))]
            if len(itimes) != n:
                raise ValueError("inputs_time must have one entry per period")
        for i, d in enumerate(decs):  # check the inputs before spending any solves
            if itimes[i] is not None:
                info_ = self.fc.info
                info_.record(f"planner.{kind}.inputs", d, itimes[i], 1, Ts[i])
        out = {k: np.zeros((n, L)) for k in ("E", "P", "C", "R", "short")}
        req_tot = np.zeros(n)
        nominal = float(np.sum(self.fc.stacks.nom))
        offers = [self._offer(x) for x in self.levels]
        info = self.fc.info
        for i, (T, d) in enumerate(zip(Ts, decs)):
            if T - info.gate < d:
                raise ValueError(f"decision time {d} is after the cutoff of {T}")
            sf = self.fc.stacks.forecast_stack(T, d, float(outage[i]))
            st = PeriodStack(*[np.asarray(a, dtype=float) for a in sf.lp_args()])
            req = self.fc.calendar.requirements(T)
            req_tot[i] = float(sum(req))
            for j, off in enumerate(offers):
                acc = np.zeros(5)
                for e in nodes:  # Eq. (13): our offer inside LP (1)-(10), mean over error nodes
                    r = self.engine.clear(st, float(nd[i] - e + outage[i]), req, None, off)
                    acc += (r.E, r.P, r.C, r.R, r.sP + r.sC + r.sR)
                acc /= len(nodes)
                out["E"][i, j], out["P"][i, j], out["C"][i, j], out["R"][i, j], out["short"][i, j] = acc
            self.n_solves += L * len(nodes)
            used = sf.newest_avail if itimes[i] is None else max(pd.Timestamp(sf.newest_avail), itimes[i])
            info.record(f"planner.{kind}", d, used, 1, T)
        out["margin"] = nominal - (nd + outage) - req_tot
        out["ts"] = Ts
        return out

    def values(self, lad: dict, grid: ActionGrid) -> np.ndarray:
        return action_values(lad["E"], lad["R"], self.levels, grid.mw, self.cfg)


# --------------------------------------------------------------------------------------
# Reserve values under EMA's FAQ rules (state-dependent stage values)
# --------------------------------------------------------------------------------------


def ladder_prices(M: np.ndarray, levels, mw: np.ndarray) -> np.ndarray:
    """Ladder prices ``M`` (n_periods, n_levels) interpolated at the actions: (n, n_actions)."""
    lv = np.asarray(levels, float)
    M = np.atleast_2d(np.asarray(M, float))
    return np.stack([np.interp(np.asarray(mw, float), lv, m) for m in M])


def allocate(A1, A2, r_first, o_r=np.inf, o_k=np.inf, pmax: float = 100.0):
    """Reserve MW (R, K) that an engine schedules, Eq. (33): Regulation R and one stacked
    reserve K (Contingency or Primary) share the room ``A1`` of the signed row (7f) and the
    upward SOC row (24); Regulation alone is also held to ``A2`` (the down row (27d), ``inf``
    under the one-sided reading); each product is at most ``pmax`` and at most its offer
    (``o_r``, ``o_k``). The dearer product is served first (``r_first``: Regulation), which is
    what the clearing LP does with two always-clearing offers."""
    A1 = np.maximum(A1, 0.0)
    if r_first:
        R = np.minimum(np.minimum(np.minimum(A1, A2), o_r), pmax)
        K = np.minimum(np.minimum(A1 - R, o_k), pmax)
    else:
        K = np.minimum(np.minimum(A1, o_k), pmax)
        R = np.minimum(np.minimum(np.minimum(A1 - K, A2), o_r), pmax)
    return np.maximum(R, 0.0), np.maximum(K, 0.0)


class FaqReserveModel:
    """Reserve MW and their expected value for every (start state, energy action) of an
    :class:`ActionGrid`, under EMA's FAQ rules (``docs/formulation.md`` Eq. (31)-(35)).

    The start-of-period SOC of a state is the FAQ's sqrt-convention SOC of the planning
    coordinate (:func:`bessbid.soc.faq_soc_of_y`). For action x (d = max(x, 0), g = max(-x, 0))::

        A1 = min(P - x, (S - S_min - m) eta / h - d)                  signed row (7f), strict up row (24)
        A2 = (S_max - m - S) / (eta h) + d / eta^2 - g                down row (27d), two-sided reading

    ``offer`` decides the reserve MW we offer: ``one_sided`` (the allocation feasible under the
    strict one-sided rows, not cut by a one-sided engine at the planned efficiency),
    ``two_sided`` (feasible under both readings of Eq. (27d) at the planned efficiency; an
    engine with a lower efficiency, or the 'physical' down row g - d + R <= (95 - S)/(eta h),
    can cut small amounts), ``union`` (Regulation of the one-sided allocation and
    the larger stacked reserve of the two, within the signed row (7f)/(12f)). The engine then schedules ``allocate`` of the rows
    with the offers as upper bounds (an in-LP engine keeps the dearer product). ``p`` is the
    probability of the two-sided reading: the value per MW-price is (1 - p) x one-sided MW +
    p x two-sided MW. ``p = 'maxmin'`` offers ``two_sided`` (overriding ``offer``) and values the MW both readings
    schedule (they are equal). ``stack=False`` offers no stacked reserve."""

    def __init__(self, grid: ActionGrid, cfg: Config, p="maxmin", offer: str = "one_sided",
                 stack: bool = True, margin: float | None = None):
        if offer not in ("one_sided", "two_sided", "union"):
            raise ValueError("offer must be 'one_sided', 'two_sided' or 'union'")
        if p == "maxmin":
            offer, w2 = "two_sided", 1.0
        else:
            w2 = float(p)
            if not 0.0 <= w2 <= 1.0:
                raise ValueError("p must be in [0, 1] or 'maxmin'")
        self.p, self.offer, self.w2 = p, offer, w2
        m = cfg.soc_margin_mwh if margin is None else margin
        h, P = cfg.period_hours, cfg.power_mw
        eta = float(np.sqrt(cfg.round_trip_eff))
        self.soc = faq_soc_of_y(grid.y, cfg)  # Eq. (31): start-of-period SOC of each state
        S = self.soc[:, None]
        x = np.asarray(grid.mw, float)[None, :]
        d, g = np.clip(x, 0, None), np.clip(-x, 0, None)
        U = np.maximum(S - cfg.soc_min_mwh - m, 0.0) * eta / h  # Eq. (24) with margin
        A1 = np.maximum(np.minimum(P - x, U - d), 0.0)  # Eq. (7f), (24)
        A2 = np.maximum(np.maximum(cfg.soc_max_mwh - m - S, 0.0) / (eta * h) + d / eta ** 2 - g, 0.0)  # (27d)
        inf = np.full(A1.shape, np.inf)
        kcap = np.inf if stack else 0.0
        self.tables = {}
        for rk in (True, False):
            R1, K1 = allocate(A1, inf, rk, o_k=kcap, pmax=P)
            R2, K2 = allocate(A1, A2, rk, o_k=kcap, pmax=P)
            if offer == "one_sided":
                oR, oK = R1, K1
            elif offer == "two_sided":
                oR, oK = R2, K2
            else:  # one-sided Regulation, the larger stacked reserve, within the signed row (12f)
                oR = R1
                oK = np.minimum(np.maximum(K1, K2), np.maximum(P - x - R1, 0.0))
            r1 = allocate(A1, inf, rk, oR, oK, P)  # scheduled under the one-sided reading
            r2 = allocate(A1, A2, rk, oR, oK, P)  # scheduled under the two-sided reading
            self.tables[rk] = dict(oR=oR, oK=oK, R1=r1[0], K1=r1[1], R2=r2[0], K2=r2[1],
                                   Rw=(1 - w2) * r1[0] + w2 * r2[0], Kw=(1 - w2) * r1[1] + w2 * r2[1])

    def stage(self, piR: np.ndarray, piK: np.ndarray, key: str = "w") -> np.ndarray:
        """Expected reserve value per hour (S$/h) of one period, (n_states, n_actions), for
        reserve prices ``piR``, ``piK`` (n_actions,) at the actions (Eq. (34))."""
        rk = np.asarray(piR) >= np.asarray(piK)
        a, b = self.tables[True], self.tables[False]
        R = np.where(rk[None, :], a["R" + key], b["R" + key])
        K = np.where(rk[None, :], a["K" + key], b["K" + key])
        return piR[None, :] * R + piK[None, :] * K

    def lookup(self, s: int, a: int, r_first: bool) -> dict:
        """Offers and scheduled MW of state ``s`` and action ``a``: oR, oK, R1, K1, R2, K2, Rw, Kw."""
        t = self.tables[bool(r_first)]
        return {k: float(v[s, a]) for k, v in t.items()}


class StageValues:
    """State-dependent stage values F[t] (n_states, n_actions) of Eq. (34), computed on demand
    so that a month of them is never held in memory: ``base`` (n, n_actions) holds the energy
    term and the action costs; the reserve term comes from a :class:`FaqReserveModel` at the
    period's reserve prices ``piR``, ``piK`` (n, n_actions)."""

    ndim = 3

    def __init__(self, base: np.ndarray, piR: np.ndarray, piK: np.ndarray, model: FaqReserveModel,
                 hours: float):
        self.base, self.piR, self.piK, self.model, self.h = base, piR, piK, model, hours
        self.shape = (base.shape[0], len(model.soc), base.shape[1])

    def __len__(self) -> int:
        return self.shape[0]

    def __getitem__(self, t: int) -> np.ndarray:
        return self.base[t][None, :] + self.h * self.model.stage(self.piR[t], self.piK[t])

    def rows(self, idx) -> "StageValues":
        idx = np.asarray(idx)
        return StageValues(self.base[idx], self.piR[idx], self.piK[idx], self.model, self.h)


# --------------------------------------------------------------------------------------
# Dynamic programme
# --------------------------------------------------------------------------------------


def _transitions(grid: ActionGrid):
    S = np.arange(grid.n_states)[:, None] + grid.steps[None, :]
    valid = (S >= 0) & (S < grid.n_states)
    return np.clip(S, 0, grid.n_states - 1), valid


def dp_backward(F: np.ndarray, grid: ActionGrid, allowed: np.ndarray | None = None,
                V_end: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Value-to-go ``V`` (n+1, n_states) and policy (n, n_states) for values F (n, n_actions),
    or state-dependent values F (n, n_states, n_actions).

    ``allowed``: (n, n_actions) bool. ``V_end``: terminal value per state (default 0; use
    ``NEG`` entries to forbid end states)."""
    n = F.shape[0]
    nxt, valid = _transitions(grid)
    V = np.empty((n + 1, grid.n_states))
    V[n] = 0.0 if V_end is None else V_end
    pol = np.zeros((n, grid.n_states), dtype=np.int32)
    for t in range(n - 1, -1, -1):  # Eq. (21) without the ramp limit
        f = F[t]
        if allowed is not None:
            f = np.where(allowed[t], f, NEG)  # Eq. (18)-(19): banned actions
        fs = f if f.ndim == 2 else f[None, :]  # (S, A) for state-dependent values
        cand = np.where(valid, fs + V[t + 1][nxt], NEG)  # Eq. (16): stay on the Y grid
        a = cand.argmax(1)  # first maximum: idle (index 0) wins ties, then smaller actions
        pol[t] = a
        V[t] = cand[np.arange(grid.n_states), a]
    return V, pol


def ramp_active(ramp_mw: float | None, cfg: Config) -> bool:
    """True if ``ramp_mw`` restricts anything (None, <= 0 or >= 2 * power: no limit)."""
    return ramp_mw is not None and 0 < float(ramp_mw) < 2 * cfg.power_mw - 1e-9


def ramp_ok(grid: ActionGrid, ramp_mw: float | None) -> np.ndarray:
    """(n_actions, n_actions) bool: action ``a`` may follow action ``a_prev`` (rows)."""
    if ramp_mw is None or ramp_mw <= 0:
        return np.ones((grid.n_actions, grid.n_actions), bool)
    return np.abs(grid.mw[None, :] - grid.mw[:, None]) <= float(ramp_mw) + 1e-9  # Eq. (17)


def dp_backward_ramp(F: np.ndarray, grid: ActionGrid, allowed: np.ndarray | None = None,
                     V_end: np.ndarray | None = None, ramp_mw: float | None = None,
                     keep=None, policy: bool = True) -> tuple[dict | np.ndarray, np.ndarray | None]:
    """:func:`dp_backward` with a ramp limit between consecutive actions.

    State: (Y index, index of the previous action). ``F``: (n, n_actions), or (n, n_states,
    n_actions) for state-dependent values. ``V_end``: (n_states,) or
    (n_states, n_actions). Returns ``V`` with ``V[t][s, a_prev]`` (an array (n+1, S, A), or,
    with ``keep`` = iterable of t, a dict holding only those t) and the policy
    ``pol[t, s, a_prev]`` (None with ``policy=False``). Ties go to the lowest action index,
    as in :func:`dp_backward`."""
    n = F.shape[0]
    S, A = grid.n_states, grid.n_actions
    nxt, valid = _transitions(grid)
    bias = np.where(ramp_ok(grid, ramp_mw), 0.0, NEG)  # (A_prev, A)
    cols = np.arange(A)[None, :]
    Vn = np.zeros((S, A)) if V_end is None else np.asarray(V_end, float)
    if Vn.ndim == 1:
        Vn = np.repeat(Vn[:, None], A, axis=1)
    keep = None if keep is None else set(int(k) for k in keep)
    store = {} if keep is not None else np.empty((n + 1, S, A))
    pol = np.zeros((n, S, A), dtype=np.int16) if policy else None

    def put(t, v):
        if keep is None:
            store[t] = v
        elif t in keep:
            store[t] = v.copy()

    put(n, Vn)
    for t in range(n - 1, -1, -1):  # Eq. (21)
        f = F[t]
        if allowed is not None:
            f = np.where(allowed[t], f, NEG)  # Eq. (18)-(19): banned actions
        fs = f if f.ndim == 2 else f[None, :]  # (S, A) for state-dependent values
        G = np.where(valid, fs + Vn[nxt, cols], NEG)  # (S, A): take a, land in nxt; Eq. (16)
        cand = G[:, None, :] + bias[None, :, :]  # (S, A_prev, A); Eq. (17): ramp limit
        a = cand.argmax(2)
        Vt = np.maximum(np.take_along_axis(cand, a[..., None], 2)[..., 0], NEG)
        if pol is not None:
            pol[t] = a
        Vn = Vt
        put(t, Vn)
    return store, pol


def dp_forward_ramp(pol: np.ndarray, grid: ActionGrid, s0: int, a0: int = 0) -> tuple[np.ndarray, np.ndarray]:
    """Follow a ramp policy ``pol[t, s, a_prev]`` from state ``s0`` and previous action ``a0``."""
    n = pol.shape[0]
    acts = np.zeros(n, dtype=int)
    states = np.zeros(n, dtype=int)
    s, ap = int(s0), int(a0)
    for t in range(n):
        a = int(pol[t, s, ap])
        acts[t] = a
        s = s + int(grid.steps[a])
        if not 0 <= s < grid.n_states:
            raise RuntimeError("policy left the SOC grid")
        states[t] = s
        ap = a
    return acts, states


def soften_end_values(V_end: np.ndarray, grid: ActionGrid, penalty_per_mwh: float = 1e7) -> np.ndarray:
    """Replace forbidden (``NEG``) end values by a large penalty growing with the distance
    (in Y) to the nearest allowed end state, so a programme that cannot reach an allowed
    state still returns the plan that gets closest (used only as a fallback)."""
    V = np.asarray(V_end, float)
    two_d = V.ndim == 2
    Vs = V.max(axis=1) if two_d else V
    ok = Vs > NEG / 2
    if not ok.any():
        soft = -penalty_per_mwh * np.zeros_like(Vs)
    else:
        best = float(Vs[ok].min())
        dist = np.abs(grid.y[:, None] - grid.y[ok][None, :]).min(axis=1)
        soft = np.where(ok, Vs, best - penalty_per_mwh * dist)
    if not two_d:
        return soft
    # within an allowed Y, a forbidden previous action costs a smaller penalty
    return np.where(V > NEG / 2, V, soft[:, None] - (0.1 * penalty_per_mwh) * ok[:, None])


def dp_forward(pol: np.ndarray, grid: ActionGrid, s0: int, n: int | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Follow a policy from state index ``s0``; returns (action indices, state index after each)."""
    n = pol.shape[0] if n is None else n
    acts = np.zeros(n, dtype=int)
    states = np.zeros(n, dtype=int)
    s = int(s0)
    for t in range(n):
        a = int(pol[t, s])
        acts[t] = a
        s = s + int(grid.steps[a])
        if not 0 <= s < grid.n_states:
            raise RuntimeError("policy left the SOC grid")
        states[t] = s
    return acts, states


def dp_plan(F: np.ndarray, grid: ActionGrid, s0: int, allowed: np.ndarray | None = None,
            V_end: np.ndarray | None = None) -> tuple[np.ndarray, np.ndarray, float]:
    """Optimal action indices and states from ``s0``; also the optimal value."""
    V, pol = dp_backward(F, grid, allowed, V_end)
    if V[0, s0] <= NEG / 2:
        raise RuntimeError("no feasible plan from this state (terminal condition unreachable)")
    acts, states = dp_forward(pol, grid, s0)
    return acts, states, float(V[0, s0])


def terminal_values(grid: ActionGrid, y_min: float | None = None) -> np.ndarray:
    """0 for states with Y >= y_min, NEG below."""
    v = np.zeros(grid.n_states)
    if y_min is not None:
        v[grid.y < y_min - 1e-9] = NEG  # Eq. (20): terminal SOC
    return v
