"""EMA's FAQ rules of 4 Dec 2026 in the clearing replica and the backtest (made-up numbers):
signed capacity rows (Q11/Q12), SOC-limited scheduling (Q8/Q9), symmetric efficiency (Q7),
strict ties (Q16), the validator's price bounds (Q14), and the FAQ's own examples."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from test_backtest import START, synthetic_market, table
from test_engine import demand_for, rand_stack

from bessbid.backtest import engine_label, simulate
from bessbid.bids import energy_fixed, make_period_bid, regulation_only, to_table
from bessbid.config import Config
from bessbid.engine import (BessOffer, ClearingEngine, SocCaps, faq_config, price_taker_clear, soc_caps,
                            soc_cut)
from bessbid.validate import validate_table

CFG = Config()
FAQ = faq_config(CFG)
SQ = math.sqrt(0.85)
CONV = (SQ, SQ)
REQ = (110.0, 600.0, 300.0)  # requirements large enough that every cheap BESS reserve MW clears


# ---- defaults and helpers ------------------------------------------------------------------


def test_defaults_are_the_old_engine():
    assert engine_label(CFG) == "old"
    assert (CFG.engine_capacity, CFG.engine_soc, CFG.engine_tie) == ("physical", "none", "lp")
    assert engine_label(FAQ) == "faq_signed+soc:strict/in_lp+tie:strict"
    assert engine_label(FAQ.replace(engine_soc_where="post", engine_soc_cut="as_first", engine_soc_form="net")) \
        == "faq_signed+soc:net/post:as_first+tie:strict"
    with pytest.raises(ValueError, match="engine_soc_form"):
        Config(engine_soc_form="gross")
    eng = ClearingEngine(CFG)
    assert (eng.capacity, eng.tie) == ("physical", "lp")


def test_soc_caps_faq_q8_example():
    # FAQ Q8: 100 MWh at 10 % SOC holds 5 MWh usable -> 10 MW for a half-hour period,
    # "before accounting for discharge efficiency"
    c = soc_caps(10.0, CFG, CONV, "no_eta")
    assert c.up == pytest.approx(10.0)
    assert soc_caps(10.0, CFG, CONV, "strict").up == pytest.approx(10.0 * SQ)
    assert c.dis == pytest.approx(10.0 * SQ)  # the energy itself always keeps SOC >= 5 MWh
    # at 50 % SOC: 45 MWh x 0.922 / 0.5 h = 83 MW, so 100 MW of Regulation is cut
    assert soc_caps(50.0, CFG, CONV).up == pytest.approx(45 * SQ / 0.5)
    assert soc_caps(50.0, CFG, CONV).up == pytest.approx(82.97, abs=0.01)
    # charge headroom: (95 - SOC) / (eta_c h)
    assert soc_caps(50.0, CFG, CONV).chg == pytest.approx(45 / (SQ * 0.5))
    assert soc_caps(95.0, CFG, CONV).chg == 0.0 and soc_caps(5.0, CFG, CONV).up == 0.0
    # the full 100 MW needs SOC >= 5 + 100 x 0.5 / eta_d = 59.2 MWh
    assert soc_caps(5 + 50 / SQ, CFG, CONV).up == pytest.approx(100.0)
    assert soc_caps(60.0, CFG, CONV, "net").net and not soc_caps(60.0, CFG, CONV).net
    with pytest.raises(ValueError):
        soc_caps(50.0, CFG, CONV, "gross")


def test_soc_cut_orders_by_hand():
    aw = {"dis": 40.0, "chg": 0.0, "P": 0.0, "C": 20.0, "R": 40.0}
    caps = SocCaps(up=60.0)
    a = soc_cut(aw, caps, "pro_rata")
    assert (a["dis"], a["C"], a["R"]) == pytest.approx((24.0, 12.0, 24.0))
    a = soc_cut(aw, caps, "energy_first")
    assert (a["dis"], a["C"], a["R"]) == pytest.approx((0.0, 20.0, 40.0))
    a = soc_cut(aw, caps, "as_first")
    assert (a["dis"], a["C"], a["R"]) == pytest.approx((40.0, 20 / 3, 40 / 3))
    # no cut when within the cap
    assert soc_cut(aw, SocCaps(up=100.0)) == pytest.approx({**aw, "net": 40.0})
    # net form: a 60 MW charge offsets 60 MW of reserves (160 MW upward at a cap of 100)
    aw = {"dis": 0.0, "chg": 60.0, "P": 0.0, "C": 60.0, "R": 100.0}
    assert soc_cut(aw, SocCaps(up=100.0, net=True))["R"] == pytest.approx(100.0)
    a = soc_cut(aw, SocCaps(up=100.0))  # strict form: the charge does not help
    assert a["R"] + a["C"] == pytest.approx(100.0) and a["chg"] == 60.0
    # charge headroom cut first; under the signed row a smaller charge also cuts reserves
    a = soc_cut(aw, SocCaps(up=1000.0, chg=30.0, net=True))
    assert a["chg"] == 30.0 and a["R"] + a["C"] == pytest.approx(130.0)
    # the energy row: discharge never exceeds caps.dis whatever the order
    a = soc_cut({"dis": 50.0, "chg": 0.0, "P": 0.0, "C": 0.0, "R": 0.0}, SocCaps(up=80.0, dis=20.0), "as_first")
    assert a["dis"] == 20.0
    with pytest.raises(ValueError):
        soc_cut(aw, caps, "largest_first")


# ---- signed capacity rows: FAQ Q11/Q12 examples ----------------------------------------------


def _reserves(c=100.0, r=100.0, p=0.0, price=0.0):
    return dict(primary=((price, p),) if p else (), contingency=((price, c),) if c else (),
                regulation=((price, r),) if r else ())


def test_taker_faq_q12_examples():
    # both -60 (charge at 200) and +60 (discharge at 250) offered, and 200 MW of reserves
    off = BessOffer(energy=((200.0, -60.0), (250.0, 60.0)), **_reserves())
    # scheduled to charge 60 MW (price 100) -> up to 160 MW of upward reserves
    a = price_taker_clear(off, dict(E=100.0, P=5.0, C=20.0, R=50.0), capacity="faq_signed").awards
    assert a["chg"] == 60.0 and a["dis"] == 0.0
    assert a["R"] + a["C"] == pytest.approx(160.0) and a["R"] == 100.0  # Regulation first (larger margin)
    # scheduled to discharge 60 MW (price 300) -> up to 40 MW of upward reserves
    a = price_taker_clear(off, dict(E=300.0, P=5.0, C=20.0, R=50.0), capacity="faq_signed").awards
    assert a["dis"] == 60.0 and a["chg"] == 0.0 and a["R"] + a["C"] == pytest.approx(40.0)
    # the old physical rows: charge + R <= 100 and discharge + P + C + R <= 100
    a = price_taker_clear(off, dict(E=100.0, P=5.0, C=20.0, R=50.0)).awards
    assert a["R"] + a["chg"] <= 100 + 1e-9 and a["R"] + a["C"] <= 100 + 1e-9


def test_taker_faq_q11_and_one_direction():
    # FAQ Q11: -100 MW of Energy and 200 MW of upward reserves
    off = BessOffer(energy=((3000.0, -100.0),), **_reserves())
    a = price_taker_clear(off, dict(E=100.0, P=5.0, C=20.0, R=50.0), capacity="faq_signed").awards
    assert a["chg"] == 100.0 and a["R"] == 100.0 and a["C"] == 100.0
    # both directions in the money: only one is scheduled (the larger surplus)
    off = BessOffer(energy=((0.01, 50.0), (3000.0, -50.0)), regulation=((0.0, 100.0),))
    a = price_taker_clear(off, dict(E=100.0, P=5.0, C=20.0, R=50.0), capacity="faq_signed").awards
    assert min(a["chg"], a["dis"]) == 0.0 and a["chg"] == 50.0 and a["R"] == 100.0


def test_taker_soc_caps_and_net_form():
    off = BessOffer(energy=((3000.0, -60.0),), **_reserves())
    pr = dict(E=100.0, P=5.0, C=20.0, R=50.0)
    # strict form at 60 MWh: up = 55 x 0.922 / 0.5 = 101.4 MW whatever the charge
    a = price_taker_clear(off, pr, capacity="faq_signed", soc=soc_caps(60.0, CFG, CONV)).awards
    assert a["chg"] == 60.0 and a["R"] + a["C"] == pytest.approx(55 * SQ / 0.5)
    # net form: the 60 MW charge counts against it -> the full 160 MW
    a = price_taker_clear(off, pr, capacity="faq_signed", soc=soc_caps(60.0, CFG, CONV, "net")).awards
    assert a["R"] + a["C"] == pytest.approx(160.0)
    # charge headroom at 90 MWh: 5 / (0.922 x 0.5) = 10.8 MW
    a = price_taker_clear(off, pr, capacity="faq_signed", soc=soc_caps(90.0, CFG, CONV)).awards
    assert a["chg"] == pytest.approx(5 / (SQ * 0.5))
    with pytest.raises(ValueError, match="faq_signed"):
        price_taker_clear(off, pr, soc=soc_caps(60.0, CFG, CONV))


def test_maker_faq_q12_examples_in_the_lp():
    rng = np.random.default_rng(11)
    st = rand_stack(rng)
    nd = demand_for(st, 0.6)
    eng = ClearingEngine(FAQ)
    # charge 60 (always clears) + 200 MW of reserves at 0 -> 160 MW of reserves scheduled
    r = eng.clear(st, nd, REQ, None, BessOffer(energy=((3000.0, -60.0),), **_reserves()))
    assert r.chg == pytest.approx(60.0) and r.bess_award("R") + r.bess_award("C") == pytest.approx(160.0)
    # discharge 60 -> 40 MW of reserves (with scarce reserves the LP would rather sell 100 MW of
    # reserves than 60 MW of energy, so this case uses ordinary requirements)
    r = eng.clear(st, nd, (110.0, 300.0, 105.0), None, BessOffer(energy=((0.0, 60.0),), **_reserves()))
    assert r.dis == pytest.approx(60.0) and r.bess_award("R") + r.bess_award("C") == pytest.approx(40.0)
    # the same offers under the old physical rows: charge + R <= 100
    old = ClearingEngine(CFG).clear(st, nd, REQ, None, BessOffer(energy=((3000.0, -60.0),), **_reserves()))
    assert old.chg + old.bess_award("R") <= 100 + 1e-6
    # both directions offered to always clear: the LP alone would clear both; FAQ Q12 keeps one
    both = BessOffer(energy=((0.0, 50.0), (3000.0, -50.0)), regulation=((0.0, 100.0),))
    r_old = ClearingEngine(CFG).clear(st, nd, REQ, None, both)
    assert r_old.dis > 1 and r_old.chg > 1
    r = eng.clear(st, nd, REQ, None, both)
    assert min(r.dis, r.chg) == 0.0 and max(r.dis, r.chg) == pytest.approx(50.0) and r.n_exclusive == 1
    # each direction <= 100 MW
    r = eng.clear(st, nd, REQ, None, BessOffer(energy=((3000.0, -100.0), (3500.0, -50.0)), **_reserves()))
    assert r.chg == pytest.approx(100.0)


def test_maker_soc_rows_in_lp():
    rng = np.random.default_rng(12)
    st = rand_stack(rng)
    nd = demand_for(st, 0.6)
    eng = ClearingEngine(FAQ)
    off = BessOffer(regulation=((0.01, 100.0),))
    free = eng.clear(st, nd, REQ, None, off)
    assert free.bess_award("R") == pytest.approx(100.0)
    for soc, form, exp in ((50.0, "strict", 45 * SQ / 0.5), (50.0, "no_eta", 90.0), (10.0, "no_eta", 10.0),
                           (60.0, "strict", 100.0)):
        r = eng.clear(st, nd, REQ, None, off, soc=soc_caps(soc, CFG, CONV, form))
        assert r.bess_award("R") == pytest.approx(exp)
    # the cut makes our Regulation scarcer: its price can only rise
    r = eng.clear(st, nd, REQ, None, off, soc=soc_caps(10.0, CFG, CONV))
    assert r.R >= free.R - 1e-9
    # a discharge offer is held to the stored energy (energy row), whatever the form
    r = eng.clear(st, nd, REQ, None, BessOffer(energy=((0.0, 100.0),)), soc=soc_caps(20.0, CFG, CONV, "no_eta"))
    assert r.dis == pytest.approx(15 * SQ / 0.5)
    # net form: a charge frees upward room; strict form: it does not
    off = BessOffer(energy=((3000.0, -40.0),), **_reserves())
    r = eng.clear(st, nd, REQ, None, off, soc=soc_caps(60.0, CFG, CONV, "net"))
    assert r.bess_award("R") + r.bess_award("C") == pytest.approx(140.0)
    r = eng.clear(st, nd, REQ, None, off, soc=soc_caps(60.0, CFG, CONV, "strict"))
    assert r.bess_award("R") + r.bess_award("C") == pytest.approx(55 * SQ / 0.5)


def test_maker_strict_tie():
    rng = np.random.default_rng(13)
    st = rand_stack(rng)
    nd = demand_for(st, 0.6)
    # requirement 30 MW and our 100 MW Regulation at 5.00 below every generator offer: our band
    # is marginal and sets the price at its own offer
    off = BessOffer(regulation=((5.0, 100.0),))
    r_lp = ClearingEngine(CFG).clear(st, nd, (110.0, 300.0, 30.0), None, off)
    assert r_lp.R == pytest.approx(5.0) and r_lp.bess_award("R") == pytest.approx(30.0)
    r = ClearingEngine(FAQ).clear(st, nd, (110.0, 300.0, 30.0), None, off)
    assert r.bess_award("R") == 0.0 and r.R > 5.0 and r.n_tie == 1
    # a band strictly in the money is unaffected
    r = ClearingEngine(FAQ).clear(st, nd, REQ, None, off)
    assert r.bess_award("R") == pytest.approx(100.0) and r.n_tie == 0


def test_old_engine_unchanged_by_the_new_code():
    rng = np.random.default_rng(14)
    a, b = ClearingEngine(CFG, warm_start=False), ClearingEngine(CFG.replace(engine_soc="faq"), warm_start=False)
    for _ in range(5):
        st = rand_stack(rng)
        nd = demand_for(st, 0.6)
        off = BessOffer(energy=((0.01, 30.0),), regulation=((0.01, 70.0),))
        x, y = a.clear(st, nd, REQ, None, off), b.clear(st, nd, REQ, None, off)
        assert x.price_tuple() == y.price_tuple() and x.awards == y.awards


# ---- backtest under the FAQ engine -------------------------------------------------------------


@pytest.fixture(scope="module")
def md():
    return synthetic_market()


@pytest.mark.parametrize("mode", ["maker", "taker"])
@pytest.mark.parametrize("where", ["in_lp", "post"])
def test_regulation_100_is_cut_at_50pct(md, mode, where):
    tbl = table(lambda d, p: regulation_only(d, p, CFG))
    old = simulate(tbl, data=md, mode=mode, start=START, days=1)
    for form, cap in (("strict", 45 * SQ / 0.5), ("no_eta", 90.0), ("net", 45 * SQ / 0.5)):
        c = FAQ.replace(engine_soc_where=where, engine_soc_form=form)
        r = simulate(tbl, data=md, mode=mode, start=START, days=1, cfg=c)
        f = r.frame
        assert np.allclose(f["aw_R"], cap) and np.allclose(f["cut_R"], 100 - cap)
        assert (f["soc_end"] == 50.0).all()  # zero activation: SOC stays at 50
        assert r.summary["cut_periods"] == 48 and r.summary["cut_R_mw"] == pytest.approx(48 * (100 - cap))
        # settlement exactly per FAQ Q4 on the final quantities
        assert f["rev_R"].to_numpy() == pytest.approx((f["R"] * f["aw_R"] * 0.5).to_numpy())
        if mode == "taker" or where == "post":  # prices are those of the uncut clearing
            assert f["R"].to_numpy() == pytest.approx(old.frame["R"].to_numpy())
            assert r.summary["revenue"] == pytest.approx(old.summary["revenue"] * cap / 100)


def test_soc_carried_from_the_cleared_schedule(md):
    # charge 50 MW for 4 periods from 50 MWh: the headroom cap binds in the second period
    def fn(d, p):
        if p <= 4:
            return make_period_bid(d, p, CFG, energy=[(3000.0, -50.0)])
        if 20 <= p <= 23:
            return energy_fixed(d, p, 100.0, CFG, regulation_mw=0.0)
        return regulation_only(d, p, CFG)
    tbl = table(fn)
    for mode in ("maker", "taker"):
        r = simulate(tbl, data=md, mode=mode, start=START, days=1, cfg=FAQ, convention="sqrt")
        f = r.frame
        soc = 50.0
        for i in range(48):  # SOC is carried from the final awards, symmetric efficiency (FAQ Q7)
            assert f["soc_start"].iloc[i] == pytest.approx(soc)
            soc += 0.5 * (SQ * f["chg"].iloc[i] - f["dis"].iloc[i] / SQ)
        assert f["chg"].iloc[0] == pytest.approx(50.0) and f["soc_end"].iloc[0] == pytest.approx(50 + 25 * SQ)
        assert f["chg"].iloc[1] == pytest.approx((95 - 50 - 25 * SQ) / (SQ * 0.5))
        assert f["soc_end"].iloc[1] == pytest.approx(95.0) and f["chg"].iloc[2] == 0.0
        assert f["cut_chg"].iloc[2] == pytest.approx(50.0)
        assert (f["soc_end"] <= 95 + 1e-9).all() and (f["soc_end"] >= 5 - 1e-9).all()
        assert r.summary["breach_periods"] == 0
        # at 95 MWh the 100 MW of Regulation fit (cap 166 MW); the discharge block then drains
        assert f["aw_R"].iloc[10] == pytest.approx(100.0)
        assert f["dis"].iloc[19] == pytest.approx(100.0)
    with pytest.raises(ValueError, match="soc_policy"):
        simulate(tbl, data=md, mode="maker", start=START, days=1, cfg=FAQ, soc_policy="clip")
    with pytest.raises(ValueError, match="engine"):
        simulate(tbl, data=md, mode="maker", start=START, days=1, cfg=FAQ, engine=ClearingEngine(CFG))


def test_compare_engines_and_evaluate_rows(md):
    from bessbid.evaluate import compare_engines

    tbl = table(lambda d, p: regulation_only(d, p, CFG))
    # a one-day "month" is enough for the comparison helper
    import bessbid.evaluate as ev

    tables = {"regulation": {"x": tbl}}
    orig = ev.simulate

    def sim(b, m, data, **kw):
        return orig(b, None, data, start=START, days=1, **kw)
    ev.simulate = sim
    try:
        df = compare_engines(tables, md, CFG, {"old": CFG, "faq": FAQ}, modes=("maker", "taker"))
    finally:
        ev.simulate = orig
    allrow = df[(df["month"] == "ALL") & (df["mode"] == "maker")].set_index("variant")
    assert allrow.loc["old", "cut_mw"] == 0.0 and allrow.loc["faq", "cut_periods"] == 48
    assert allrow.loc["faq", "revenue"] < allrow.loc["old", "revenue"]
    assert allrow.loc["faq", "engine"] == engine_label(FAQ)


# ---- validator: FAQ Q14 price bounds, Q16 ordering ---------------------------------------------


def test_validator_faq_price_bounds():
    cfg = CFG.replace(offer_price_min=-4500.0)
    bids = [make_period_bid(pd.Timestamp("2026-11-01").date(), p, cfg,
                            energy=[(-10.0, -20.0)] if p == 1 else [(4500.0, 20.0)] if p == 2 else [],
                            regulation=[(0.0, 50.0)]) for p in range(1, 49)]
    tbl = to_table(bids)
    assert not [v for v in validate_table(tbl, cfg) if v.severity == "error"]
    vs = [v for v in validate_table(tbl, cfg, faq=True) if v.severity == "error"]
    assert [v.code for v in vs] == ["faq_price_bounds"]  # -10 is out; 0 and 4500 are inclusive
    # Q16 ordering: charge prices must lie below discharge prices; pairs may start at Pair 1
    tbl2 = tbl.copy()
    tbl2.loc[0, ["price_1", "quantity_1", "price_2", "quantity_2"]] = [50.0, 10.0, 60.0, -10.0]
    codes = {v.code for v in validate_table(tbl2, cfg, faq=True)}
    assert "charge_below_discharge" in codes


# ---- two-sided Regulation (engine_reg_down, the 'faq_2s' reading) -----------------------------

FAQ2 = faq_config(CFG, two_sided=True)
S_STAR = (95 + 5 * 0.85) / (1 + 0.85)  # the SOC at which both rows give the same Regulation


def _reg_limit(soc: float) -> float:
    """Regulation alone (no energy) allowed by both rows, by hand: min(up, down)."""
    up = (soc - 5) * SQ / 0.5
    down = (95 - soc) / (SQ * 0.5)
    return min(up, down, 100.0)


def test_two_sided_caps_by_hand():
    assert engine_label(FAQ2) == "faq_signed+soc:strict/in_lp+reg2s+tie:strict"
    assert faq_config(FAQ2).engine_reg_down and not faq_config(FAQ2, two_sided=False).engine_reg_down
    with pytest.raises(ValueError, match="engine_reg_down"):
        Config(engine_reg_down=True)
    assert S_STAR == pytest.approx(53.65, abs=0.005)
    c = soc_caps(S_STAR, CFG, CONV, reg_down=True)
    assert c.up == pytest.approx(89.7, abs=0.05) and c.down == pytest.approx(89.7, abs=0.05)
    assert c.down == c.chg and c.rte == pytest.approx(0.85)
    assert soc_caps(60.0, CFG, CONV, reg_down=True).down == pytest.approx(75.9, abs=0.05)
    assert soc_caps(60.0, CFG, CONV).down == np.inf
    assert _reg_limit(50.0) == pytest.approx(83.0, abs=0.05)  # the up row binds at 50 MWh
    # binds(): a 100 MW Regulation offer at 60 MWh exceeds only the down row
    c60 = soc_caps(60.0, CFG, CONV, reg_down=True)
    assert c60.binds(0.0, 0.0, 100.0, reg=100.0) and not c60.binds(0.0, 0.0, 100.0)


@pytest.mark.parametrize("soc,exp", [(S_STAR, 89.7), (60.0, 75.9), (50.0, 83.0)])
def test_two_sided_regulation_maker_and_taker(soc, exp):
    rng = np.random.default_rng(21)
    st = rand_stack(rng)
    nd = demand_for(st, 0.6)
    off = BessOffer(regulation=((0.01, 100.0),))
    caps = soc_caps(soc, CFG, CONV, reg_down=True)
    r = ClearingEngine(FAQ2).clear(st, nd, REQ, None, off, soc=caps)
    assert r.bess_award("R") == pytest.approx(exp, abs=0.05)
    assert r.bess_award("R") == pytest.approx(_reg_limit(soc))
    a = price_taker_clear(off, dict(E=100.0, P=5.0, C=20.0, R=50.0), capacity="faq_signed", soc=caps).awards
    assert a["R"] == pytest.approx(_reg_limit(soc))


def test_two_sided_charge_and_discharge_terms():
    pr = dict(E=100.0, P=5.0, C=20.0, R=50.0)
    caps = soc_caps(60.0, CFG, CONV, reg_down=True)  # down = 75.9 MW
    # charging 40 MW uses 40 MW of the down room: Regulation <= 35.9, Contingency fills the rest
    off = BessOffer(energy=((3000.0, -40.0),), **_reserves())
    a = price_taker_clear(off, pr, capacity="faq_signed", soc=caps).awards
    assert a["chg"] == pytest.approx(40.0) and a["R"] == pytest.approx(caps.down - 40.0)
    assert a["R"] + a["C"] == pytest.approx(caps.up)  # the strict up row still holds
    # discharging 30 MW frees 30 / 0.85 MW of down room, but the signed row takes 30 MW
    off = BessOffer(energy=((0.01, 30.0),), regulation=((0.01, 100.0),))
    a = price_taker_clear(off, dict(E=300.0, P=5.0, C=20.0, R=50.0), capacity="faq_signed", soc=caps).awards
    assert a["dis"] == pytest.approx(30.0) and a["R"] == pytest.approx(70.0)
    # the same in the LP
    rng = np.random.default_rng(22)
    st = rand_stack(rng)
    nd = demand_for(st, 0.6)
    r = ClearingEngine(FAQ2).clear(st, nd, REQ, None, BessOffer(energy=((3000.0, -40.0),), **_reserves()), soc=caps)
    assert r.chg == pytest.approx(40.0) and r.bess_award("R") == pytest.approx(caps.down - 40.0)
    # one-sided engine on the same offer: Regulation keeps its 100 MW (the up cap is 101.4)
    r1 = ClearingEngine(FAQ).clear(st, nd, REQ, None, BessOffer(energy=((3000.0, -40.0),), **_reserves()),
                                   soc=soc_caps(60.0, CFG, CONV))
    assert r1.bess_award("R") == pytest.approx(100.0)


def test_two_sided_post_cut_orders():
    caps = SocCaps(up=150.0, chg=60.0, down=60.0, rte=0.85)
    aw = {"dis": 0.0, "chg": 40.0, "P": 0.0, "C": 0.0, "R": 40.0}  # charge + R = 80 > 60
    a = soc_cut(aw, caps, "as_first")
    assert (a["chg"], a["R"]) == pytest.approx((40.0, 20.0))
    a = soc_cut(aw, caps, "energy_first")
    assert (a["chg"], a["R"]) == pytest.approx((20.0, 40.0))
    a = soc_cut(aw, caps, "pro_rata")
    assert (a["chg"], a["R"]) == pytest.approx((30.0, 30.0))
    # a discharge relaxes the down row by dis / rte
    aw = {"dis": 17.0, "chg": 0.0, "P": 0.0, "C": 0.0, "R": 80.0}
    assert soc_cut(aw, caps, "as_first")["R"] == pytest.approx(80.0)
    assert soc_cut(aw, SocCaps(up=150.0, down=50.0, rte=0.85), "as_first")["R"] == pytest.approx(70.0)


@pytest.mark.parametrize("mode", ["maker", "taker"])
def test_two_sided_backtest_hold_60(md, mode):
    # charge to 60 MWh in period 1, then Regulation 100: cut to 75.9 MW under faq_2s, never under faq
    need = round(10 / (SQ * 0.5), 1)
    def fn(d, p):
        if p == 1:
            return make_period_bid(d, p, CFG, energy=[(3000.0, -need)], regulation=[(0.01, 100 - need)])
        return regulation_only(d, p, CFG)
    tbl = table(fn)
    r1 = simulate(tbl, data=md, mode=mode, start=START, days=1, cfg=FAQ, convention="sqrt")
    r2 = simulate(tbl, data=md, mode=mode, start=START, days=1, cfg=FAQ2, convention="sqrt")
    s = 50 + 0.5 * SQ * need
    assert r1.frame["aw_R"].iloc[5] == pytest.approx(100.0) and r1.summary["cut_periods"] == 0
    assert r2.frame["aw_R"].iloc[5] == pytest.approx((95 - s) / (SQ * 0.5))
    assert r2.frame["cut_R"].iloc[5] == pytest.approx(100 - (95 - s) / (SQ * 0.5))
    assert r2.summary["engine"].endswith("reg2s+tie:strict")
