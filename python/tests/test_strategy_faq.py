"""The full strategy with the FAQ objective (the default) on the synthetic market: the offers
follow the FAQ offered-MW rule and the strict one-sided SOC cap, the SOC stays inside the
limits under the square-root convention, replays under EMA's FAQ engine variants cut nothing,
'maxmin' is not cut under the two-sided reading either (engine efficiency sqrt(0.85)), and the information cut holds."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

import synth_market as sm
from perturb import perturb_clearing, perturb_predispatch, perturb_stacks

from bessbid.backtest import MarketData, simulate
from bessbid.bids import offered_capacity, to_table
from bessbid.config import Config
from bessbid.engine import faq_config
from bessbid.infoset import InfoSet
from bessbid.soc import check_soc
from bessbid.strategy import check_complete
from bessbid.strategy_full import FullParams, plan_config, plan_month
from bessbid.validate import errors, validate_table

MONTH = "2026-08"
CFG = Config()
ETA = math.sqrt(0.85)
BASE = dict(levels=(-50.0, 0.0, 50.0, 100.0), use_nodes=False)
#: the one-sided valuation (p = 0); the default ('maxmin') is tested below
PARAMS = FullParams(**BASE, p_reg_two_sided=0.0)


@pytest.fixture(scope="module")
def world():
    return sm.build(days=70)


@pytest.fixture(scope="module")
def md(world):
    return MarketData.from_frames(world["stacks"], world["clearing"])


def _plan(world, params=PARAMS):
    info = sm.info_from(world)
    bids, frame, inf = plan_month(MONTH, info, CFG, params)
    info.assert_no_leak()
    return bids, frame, inf


@pytest.fixture(scope="module")
def planned(world):
    return _plan(world)


@pytest.fixture(scope="module")
def planned_maxmin(world):
    p = FullParams(**BASE)
    assert p.p_reg_two_sided == "maxmin" and p.plan_margin_mwh == 0.0  # the defaults
    return _plan(world, p)


def _check_offers(bids, frame, inf, two_sided: bool):
    check_complete(bids, MONTH)
    assert not errors(validate_table(to_table(bids), CFG, MONTH))
    m = inf["faq"]["soc_margin_mwh"]
    assert m == PARAMS.plan_margin_mwh == 0.0
    S = frame["soc_faq_start"].to_numpy()
    for i, pb in enumerate(bids):
        assert offered_capacity(pb) <= 100 + 1e-9  # Eq. (12f)
        x = pb.discharge_mw - pb.charge_mw
        R = sum(b.mw for b in pb.regulation)
        K = sum(b.mw for b in pb.contingency)
        assert not pb.primary
        assert R == pytest.approx(frame["regulation_mw"].iat[i]) and K == pytest.approx(frame["stack_mw"].iat[i])
        # strict one-sided upward cap with the plan's margin, Eq. (24)
        assert pb.discharge_mw + R + K <= (S[i] - 5.0 - m) * ETA / 0.5 + 1e-6
        if two_sided:  # Eq. (27d)
            assert ETA * (pb.charge_mw + R) - pb.discharge_mw / ETA <= (95.0 - m - S[i]) / 0.5 + 1e-6
        for b in pb.energy:  # always-clearing prices
            assert b.price == (CFG.discharge_floor_price if b.mw > 0 else CFG.charge_cap_price)
        assert x == pytest.approx(frame["energy_mw"].iat[i])
    assert inf["soc_check"]["ok"] and inf["warnings"] == []


def test_offers_follow_the_faq_rules(planned):
    bids, frame, inf = planned
    _check_offers(bids, frame, inf, two_sided=False)
    mw = frame["energy_mw"].to_numpy()
    assert mw.min() >= -PARAMS.charge_cap_mw
    assert PARAMS.charge_ban_in_events is False and FullParams(objective="legacy").charge_ban_in_events
    ev = frame["event"].to_numpy()
    assert (mw[ev] <= PARAMS.event_discharge_cap_mw).all() and (mw[~ev] <= PARAMS.discharge_cap_mw).all()
    # Contingency is offered on top of Regulation 100 while charging (FAQ Q11)
    chg = mw < 0
    assert chg.any() and (frame["stack_mw"].to_numpy()[chg] > 0).any()
    assert np.isclose(frame.loc[chg, "regulation_mw"], 100.0).mean() > 0.5
    assert inf["faq"]["p_reg_two_sided"] == PARAMS.p_reg_two_sided
    assert inf["faq"]["offer"] == inf["faq"]["offer_param"] == PARAMS.faq_offer == "one_sided"


def test_plan_soc_under_the_sqrt_convention(planned):
    bids, frame, inf = planned
    mw = frame["energy_mw"].to_numpy()
    dis, chg = np.clip(mw, 0, None), np.clip(-mw, 0, None)
    pc = plan_config(CFG, PARAMS)
    c = check_soc(dis, chg, pc, margin=pc.soc_margin_mwh - 1e-6, terminal_mwh=50.0)
    assert c.ok, c.to_dict()
    soc = 50.0 + np.cumsum(0.5 * (ETA * chg - dis / ETA))
    assert np.allclose(frame["soc_faq"], soc)
    assert np.allclose(frame["soc_faq_start"], np.concatenate([[50.0], soc[:-1]]))
    # the plan lifts the SOC above 50 MWh early, where 100 MW of reserve needs 59.2 MWh
    assert frame["soc_faq_start"].iloc[48:].mean() > 55.0


@pytest.mark.parametrize("variant", ["in_lp", "post_energy_first", "post_pro_rata", "net_post_as_first"])
def test_replay_under_faq_engines_cuts_nothing(planned, md, variant):
    bids, frame, inf = planned
    f = faq_config(CFG)
    f = {"in_lp": f, "post_energy_first": f.replace(engine_soc_where="post", engine_soc_cut="energy_first"),
         "post_pro_rata": f.replace(engine_soc_where="post", engine_soc_cut="pro_rata"),
         "net_post_as_first": f.replace(engine_soc_form="net", engine_soc_where="post",
                                        engine_soc_cut="as_first")}[variant]
    for mode in ("maker", "taker"):
        r = simulate(to_table(bids), MONTH, md, mode=mode, convention="sqrt", cfg=f)
        s = r.summary
        assert s["cut_mw"] == pytest.approx(0.0) and s["breach_periods"] == 0
        assert s["dis_mwh"] == pytest.approx(float(np.clip(frame["energy_mw"], 0, None).sum() * 0.5))
        assert s["soc_min"] >= 5.0


def test_maxmin_is_never_cut_under_either_reading(planned_maxmin, md):
    bids, frame, inf = planned_maxmin
    _check_offers(bids, frame, inf, two_sided=True)
    # 'maxmin' overrides faq_offer; the plan info records the effective offer mode
    assert inf["faq"]["offer_param"] == "one_sided" and inf["faq"]["offer"] == "two_sided"
    for two in (False, True):
        for where, cut in (("in_lp", "pro_rata"), ("post", "energy_first")):
            f = faq_config(CFG, two_sided=two).replace(engine_soc_where=where, engine_soc_cut=cut)
            r = simulate(to_table(bids), MONTH, md, mode="maker", convention="sqrt", cfg=f)
            assert r.summary["cut_mw"] == pytest.approx(0.0)


def test_two_sided_weight_moves_the_soc_down(planned, world):
    """p = 1 values Regulation under the down row, so the plan holds a lower SOC than p = 0
    (the best constant SOC under both rows is 53.65 MWh, Eq. (27e))."""
    _, f0, _ = _plan(world, FullParams(**BASE, p_reg_two_sided=0.0))
    _, f1, _ = _plan(world, FullParams(**BASE, p_reg_two_sided=1.0))
    assert f1["soc_faq_start"].median() < f0["soc_faq_start"].median()
    assert 50.0 <= f1["soc_faq_start"].median() <= 62.0


def test_bids_up_to_T_ignore_data_not_legal_at_T(world, planned):
    bids, *_ = planned
    T = pd.Timestamp("2026-08-12 14:00")
    t = T - pd.Timedelta(minutes=CFG.gate_closure_min)
    info = InfoSet(CFG, perturb_clearing(world["clearing"], t), perturb_predispatch(world["predispatch"], t),
                   None, perturb_stacks(world["stacks"], t))
    bids2, _, _ = plan_month(MONTH, info, CFG, PARAMS)
    info.assert_no_leak()
    a = [pb for pb in bids if pb.start <= T]
    b = [pb for pb in bids2 if pb.start <= T]
    pd.testing.assert_frame_equal(to_table(a), to_table(b))


def test_guard_everywhere_keeps_the_month_end_target(world):
    bids, frame, inf = _plan(world, FullParams(**BASE, guard_price=-1e9))
    _check_offers(bids, frame, inf, two_sided=False)
    mw = frame["energy_mw"].to_numpy()
    assert set(frame["source"].to_numpy()[mw < 0]) <= {"guard", "guard_blocked"}


def test_event_charging_ban_can_be_restored(world):
    bids, frame, inf = _plan(world, FullParams(**BASE, no_charge_in_events=True))
    mw = frame["energy_mw"].to_numpy()
    assert (mw[frame["event"].to_numpy()] >= 0).all()


def test_faq_objective_needs_the_faq_capacity_rule(world):
    with pytest.raises(ValueError, match="capacity_rule"):
        plan_month(MONTH, sm.info_from(world), Config(capacity_rule="strict"), PARAMS)
