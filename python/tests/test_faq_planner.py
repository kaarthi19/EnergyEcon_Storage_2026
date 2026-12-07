"""Planner pieces of the FAQ objective (docs/formulation.md Eq. (31)-(35)): the planning
coordinate, the reserve allocation, the reserve model's stage values against hand-computed
numbers, the state-dependent dynamic programme, and the ladder offer."""

from __future__ import annotations

import math

import numpy as np
import pytest

from bessbid.config import Config
from bessbid.planner import (FaqReserveModel, StageValues, ValueModel, allocate, dp_backward, dp_forward,
                             ladder_prices, make_action_grid)
from bessbid.soc import faq_soc_of_y, plan_coord, y_bounds, y_terminal_min
from bessbid.strategy_full import FullParams, plan_config

ETA = math.sqrt(0.85)
SQRT = Config(efficiency_conventions=((ETA, ETA),), soc_margin_mwh=0.0)


def _grid(cfg=SQRT):
    return make_action_grid(cfg, max_charge_mw=50.0, max_discharge_mw=100.0, y_step=0.5, charge_step_mw=2.0)


def test_planning_coordinate_and_bounds():
    g = _grid()
    # Y = s0 + N: 1 MW of charge per 0.5 MWh step (2 MW actions), 0.85 MW of discharge (1.7 MW actions)
    assert set(np.round(g.mw[g.mw < 0], 6)) == {-2.0 * k for k in range(1, 26)}
    assert np.allclose(g.dy(np.arange(g.n_actions)), 0.5 * (np.clip(-g.mw, 0, None) - np.clip(g.mw, 0, None) / 0.85))
    assert 50.0 in set(np.round(g.y, 9))  # the initial SOC is a grid state
    lo, hi = y_bounds(SQRT)
    assert faq_soc_of_y(lo, SQRT) == pytest.approx(5.0) and faq_soc_of_y(hi, SQRT) == pytest.approx(95.0)
    assert g.y[0] >= lo - 1e-9 and g.y[-1] <= hi + 1e-9
    assert y_terminal_min(SQRT) == pytest.approx(50.0)
    # the envelope (eta_c,max = 1): Y is the binding SOC itself, as before
    assert y_bounds(Config(soc_margin_mwh=2.0)) == pytest.approx((7.0, 93.0))
    # plan_coord follows the bid MW: 20 MW charge for one period = +10 MWh grid side
    assert plan_coord([0.0], [20.0], SQRT)[-1] == pytest.approx(60.0)
    assert faq_soc_of_y(60.0, SQRT) == pytest.approx(50.0 + 10.0 * ETA)


def test_allocate_hand_cases():
    # room 120 (charge 20), Regulation first: R = 100 (rating), K = 20
    R, K = allocate(np.array([120.0]), np.array([np.inf]), True)
    assert (R[0], K[0]) == (100.0, 20.0)
    # two-sided: Regulation held to 55.6 by the down row, K takes the rest of the room
    R, K = allocate(np.array([101.676]), np.array([55.6187]), True)
    assert R[0] == pytest.approx(55.6187) and K[0] == pytest.approx(101.676 - 55.6187)
    # offers cap both; the stacked reserve first when it is dearer
    R, K = allocate(np.array([90.0]), np.array([np.inf]), False, o_r=80.0, o_k=30.0)
    assert (R[0], K[0]) == (60.0, 30.0)
    R, K = allocate(np.array([-5.0]), np.array([np.inf]), True)
    assert (R[0], K[0]) == (0.0, 0.0)


def _state(g, y):
    return g.state_of(y)


def _act(g, mw):
    return int(np.argmin(np.abs(g.mw - mw)))


def test_reserve_model_hand_values():
    """Eq. (33)-(34) at S = 50 and S = 60.14 MWh (sqrt convention, no margin)."""
    g = _grid()
    one = FaqReserveModel(g, SQRT, p=0.0, offer="one_sided")
    two = FaqReserveModel(g, SQRT, p=1.0, offer="one_sided")
    half = FaqReserveModel(g, SQRT, p=0.5, offer="one_sided")
    mm = FaqReserveModel(g, SQRT, p="maxmin")
    s50, s61 = _state(g, 50.0), _state(g, 61.0)
    assert one.soc[s61] == pytest.approx(60.1415, abs=1e-4)
    idle, chg20, dis = _act(g, 0.0), _act(g, -20.0), _act(g, 30.6)
    assert g.mw[chg20] == -20.0 and g.mw[dis] == pytest.approx(30.6)
    # S = 50, idle: U = 45 eta / 0.5 = 82.976 MW; the down row allows 97.6, so it does not bind
    t = one.lookup(s50, idle, True)
    assert t["oR"] == pytest.approx(82.9759, abs=1e-4) and t["oK"] == 0.0
    assert t["R2"] == pytest.approx(82.9759, abs=1e-4)
    # S = 60.14, charge 20: room min(120, 101.676) -> R 100, K 1.676 (one-sided);
    # the down row 75.619 - 20 = 55.619 holds Regulation under the two-sided reading
    t = half.lookup(s61, chg20, True)
    assert t["oR"] == pytest.approx(100.0) and t["oK"] == pytest.approx(1.6759, abs=1e-4)
    assert t["R1"] == pytest.approx(100.0) and t["K1"] == pytest.approx(1.6759, abs=1e-4)
    assert t["R2"] == pytest.approx(55.6187, abs=1e-4) and t["K2"] == pytest.approx(1.6759, abs=1e-4)
    assert t["Rw"] == pytest.approx(77.8094, abs=1e-4)
    # discharge 30.6 MW: Regulation 69.4 under both readings (a discharge relaxes the down row)
    t = one.lookup(s61, dis, True)
    assert (t["R1"], t["R2"], t["K1"]) == pytest.approx((69.4, 69.4, 0.0))
    # maxmin offers what the two-sided reading schedules: R 75.619, K 24.381 at idle
    t = mm.lookup(s61, idle, True)
    assert t["oR"] == pytest.approx(75.6187, abs=1e-4) and t["oK"] == pytest.approx(24.3813, abs=1e-4)
    assert (t["R1"], t["K1"]) == pytest.approx((t["R2"], t["K2"]))
    # stage values (S$/h) at piR = 10, piK = 5 for every action
    piR, piK = np.full(g.n_actions, 10.0), np.full(g.n_actions, 5.0)
    assert one.stage(piR, piK)[s50, idle] == pytest.approx(829.759, abs=1e-3)
    assert two.stage(piR, piK)[s61, chg20] == pytest.approx(10 * 55.6187 + 5 * 1.6759, abs=1e-3)
    assert half.stage(piR, piK)[s61, chg20] == pytest.approx(0.5 * (1000 + 8.3795) + 0.5 * (556.187 + 8.3795),
                                                            abs=1e-3)
    # the stacked reserve goes first when it is dearer: K = 50 (its offer) at S = 60.14, charge 20
    v = one.stage(np.full(g.n_actions, 5.0), np.full(g.n_actions, 10.0))
    t = one.lookup(s61, chg20, False)
    assert v[s61, chg20] == pytest.approx(5 * t["R1"] + 10 * t["K1"])
    # every offer respects the signed row and the strict upward cap
    union = FaqReserveModel(g, SQRT, p=0.5, offer="union")
    for rk in (True, False):  # union: within the signed row only (a one-sided engine may cut it)
        tb = union.tables[rk]
        assert np.all(tb["oR"] + tb["oK"] <= np.maximum(100 - g.mw[None, :], 0) + 1e-9)
        assert np.all(tb["oR"] == one.tables[rk]["oR"]) and np.all(tb["oK"] >= one.tables[rk]["oK"] - 1e-9)
    for m in (one, mm):
        for rk in (True, False):
            tb = m.tables[rk]
            x = g.mw[None, :]
            U = (m.soc[:, None] - 5.0) * ETA / 0.5
            assert np.all(tb["oR"] + tb["oK"] <= np.maximum(np.minimum(100 - x, U - np.clip(x, 0, None)), 0) + 1e-9)


def test_stage_values_and_state_dependent_dp():
    """Two periods, reserve price 100, energy price 50: at S = 50 the cap holds Regulation to
    83 MW, so charging in period 1 (cost 0.5 x 20 x 50 = 500 for +9.2 MWh) is worth it when
    period 2 can then offer 99.98 MW instead of 83 (+849)."""
    g = _grid()
    m = FaqReserveModel(g, SQRT, p=0.0, stack=False)
    n = 2
    E = np.full((n, g.n_actions), 50.0)
    base = 0.5 * g.mw[None, :] * E
    piR = np.full((n, g.n_actions), 100.0)
    F = StageValues(base, piR, np.zeros_like(piR), m, 0.5)
    assert F.shape == (n, g.n_states, g.n_actions) and len(F) == n
    s0 = g.state_of(50.0)
    assert F[0][s0, _act(g, 0.0)] == pytest.approx(0.5 * 100 * 82.9759, abs=1e-3)
    allowed = np.ones((n, g.n_actions), bool)
    allowed[:, g.mw > 0] = False  # no discharge (it would earn 50 per MWh here)
    V, pol = dp_backward(F, g, allowed)
    acts, states = dp_forward(pol, g, s0)
    x1 = g.mw[acts[0]]
    assert x1 < 0  # charge first
    # 20 MW -> S = 59.22 MWh and Regulation 99.98 MW in period 2; the next 2 MW step would
    # cost 50 for 0.02 MW more
    assert x1 == -20.0
    assert m.soc[states[0]] == pytest.approx(50 + 10 * ETA)
    assert m.lookup(states[0], acts[1], True)["R1"] == pytest.approx(99.98, abs=0.01)
    expect = 0.5 * (-20 * 50 + 100 * m.lookup(s0, acts[0], True)["R1"]) + 0.5 * 100 * m.lookup(states[0], acts[1], True)["R1"]
    assert V[0, s0] == pytest.approx(expect)
    # the same problem as a dense (n, S, A) array gives the same plan
    dense = np.stack([F[t] for t in range(n)])
    V2, pol2 = dp_backward(dense, g, allowed)
    assert np.array_equal(pol, pol2) and np.allclose(V, V2)


def test_value_model_faq_offer():
    class _Fc:  # the offer needs only the config
        cfg = Config()

    vm = ValueModel(_Fc(), levels=(-50.0, 0.0, 50.0), offer_mode="faq", stack="C")
    o = vm._offer(-50.0)
    assert o.regulation == ((0.01, 100.0),) and o.contingency == ((0.01, 50.0),) and not o.primary
    o = vm._offer(30.0)
    assert o.regulation == ((0.01, 70.0),) and not o.contingency
    assert ValueModel(_Fc(), levels=(-50.0, 0.0), reg_price=None)._offer(-50.0).regulation == ((0.01, 50.0),)
    with pytest.raises(ValueError):
        ValueModel(_Fc(), offer_mode="loose")
    M = np.array([[1.0, 2.0, 4.0]])
    assert np.allclose(ladder_prices(M, (-50.0, 0.0, 50.0), np.array([-25.0, 0.0, 25.0, 50.0])), [[1.5, 2.0, 3.0, 4.0]])


def test_plan_config_and_params():
    cfg = Config()
    pc = plan_config(cfg, FullParams())
    assert pc.efficiency_conventions == ((pytest.approx(ETA), pytest.approx(ETA)),)
    assert pc.soc_margin_mwh == 0.0  # the plan's margin (plan_margin_mwh)
    assert plan_config(cfg, FullParams(plan_margin_mwh=None)).soc_margin_mwh == cfg.soc_margin_mwh
    assert plan_config(cfg, FullParams(objective="legacy")) == cfg  # 'auto': every convention, cfg's margin
    assert plan_config(cfg, FullParams(plan_margin_mwh=0.5)).soc_margin_mwh == 0.5
    assert plan_config(cfg, FullParams(soc_conventions="all")).efficiency_conventions == cfg.efficiency_conventions
    for bad in (dict(objective="old"), dict(p_reg_two_sided=1.5), dict(p_reg_two_sided="max"),
                dict(faq_offer="all"), dict(faq_stack="regulation"), dict(soc_conventions="sqrt"),
                dict(plan_margin_mwh=-1.0)):
        with pytest.raises(ValueError):
            FullParams(**bad)
    assert FullParams(p_reg_two_sided="maxmin").p_reg_two_sided == "maxmin"
    with pytest.raises(ValueError):
        FaqReserveModel(_grid(), SQRT, p=2.0)
    with pytest.raises(ValueError):
        FaqReserveModel(_grid(), SQRT, offer="both")
