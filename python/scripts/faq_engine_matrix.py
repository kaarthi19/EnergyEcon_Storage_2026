"""Settle strategies and probes under EMA's FAQ engine variants (docs/market_model.md).

Three steps, each writing only to --out (outside the repository; everything there derives
from EMA's confidential data):

    # 1. plan Aug-Oct walk-forward bids for a strategy config (about 10 min per config)
    python scripts/faq_engine_matrix.py plan --data-dir D --work-dir W --out O --name default \
        --config config/default.toml
    python scripts/faq_engine_matrix.py plan ... --name band60 --band 60      # SOC band [60, 95]
    python scripts/faq_engine_matrix.py plan ... --name x --variant p0:p_reg_two_sided=0 \
        --variant pmm:p_reg_two_sided=maxmin        # several FullParams sets, ladders shared

    # 2. settle every planned strategy and the probes under every engine variant
    python scripts/faq_engine_matrix.py matrix --data-dir D --work-dir W --out O

    # 3. a November workbook on the lead-2 h forecast market of November
    python scripts/faq_engine_matrix.py november --data-dir D --work-dir W --out O --bids X.xlsx

    # perfect-foresight plans of the FAQ objective (realised ladders; an upper bound), then
    # settle them like any planned strategy (``matrix --no-probes --out O/pf``)
    python scripts/faq_engine_matrix.py pfplan ... --out O/pf --variant pf_pmm: --variant pf_p0:p_reg_two_sided=0

Options of ``matrix`` (and ``november``): ``--fill NAME ...`` also settles each named planned
strategy with its planned energy but the largest reserve offer (``NAME_fill``: Regulation
min(100, 100 - x) plus Contingency |x| while charging) and with Regulation 100 - |x| only
(``NAME_r100mE``); ``--holds X ...`` restricts the hold probes to the given SOC targets.

Probes (bid tables built here, no planning):

* ``reg100``: 100 MW of Regulation at 0.01 in every period (the fallback);
* ``hold<X>``: charge in period 1 (at 3000) to X MWh under the sqrt convention, then
  Regulation 100 only (zero activation keeps SOC at X). The charging period offers
  Regulation ``"fill"``: 100 MW under ``capacity_rule = "faq"`` (the charge counts
  negatively, FAQ Q11), 100 - charge under the pre-FAQ ``"strict"`` rule. Under the
  two-sided row with the energy-first ``post`` cut, the period-1 excess (charge + 100 MW
  against the down row's limit at 50 MWh) is taken from the charge first (for X = 60 the
  whole charge goes, and the SOC stays at 50 MWh), so that figure does not measure holding X;
* ``hold<X>_c``: the same, with Regulation 100 plus Contingency equal to the charge MW
  while charging (net offered sum 100, FAQ Q11);
* ``<strategy>_r100c``: a planned strategy with Regulation 100 and Contingency = |charge|
  in its charging periods;
* ``pf_cap50``: the perfect-foresight schedule of ``bessbid.evaluate`` (old-engine values).

A ``--band B`` plan is the full strategy planned with SOC limits [B, 95] (soc_min_frac =
(B - margin) / 100, initial and terminal SOC B) and then given an extra charge in period 1
that lifts the real SOC from 50 to B MWh (sqrt convention), so its real SOC path is the
planned one.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bessbid import io  # noqa: E402
from bessbid.backtest import PSEUDO_MONTHS, MarketData  # noqa: E402
from bessbid.bids import Band, PeriodBid, energy_fixed, from_table, make_period_bid, regulation_only, to_table  # noqa: E402
from bessbid.config import Config, load_config, load_strategy_options  # noqa: E402
from bessbid.engine import faq_config  # noqa: E402
from bessbid.evaluate import compare_engines, perfect_foresight_plan  # noqa: E402
from bessbid.periods import month_slots  # noqa: E402

SQ = math.sqrt(0.85)
#: SOC levels of the hold probes; 53.65 = (95 + 5 eta^2) / (1 + eta^2), the SOC at which the
#: up row and the two-sided down row allow the same Regulation (89.7 MW)
HOLD_TARGETS = (53.65, 60, 70, 80, 90, 95)


def variants(cfg: Config) -> dict[str, Config]:
    """Engine variants: the old engine, the FAQ capacity rows alone, the one-sided SOC variants
    and (suffix ``_2s``) the same with two-sided Regulation (``engine_reg_down``)."""
    f = faq_config(cfg, two_sided=False)
    f2 = faq_config(cfg, two_sided=True)
    return {
        "old": cfg,
        "cap_only": f.replace(engine_soc="none"),
        "strict_in_lp": f,
        "no_eta_in_lp": f.replace(engine_soc_form="no_eta"),
        "net_in_lp": f.replace(engine_soc_form="net"),
        "strict_post_pro_rata": f.replace(engine_soc_where="post", engine_soc_cut="pro_rata"),
        "strict_post_energy_first": f.replace(engine_soc_where="post", engine_soc_cut="energy_first"),
        "strict_post_as_first": f.replace(engine_soc_where="post", engine_soc_cut="as_first"),
        "no_eta_post_pro_rata": f.replace(engine_soc_form="no_eta", engine_soc_where="post"),
        "net_post_pro_rata": f.replace(engine_soc_form="net", engine_soc_where="post"),
        "strict_in_lp_2s": f2,
        "no_eta_in_lp_2s": f2.replace(engine_soc_form="no_eta"),
        "net_in_lp_2s": f2.replace(engine_soc_form="net"),
        "strict_post_pro_rata_2s": f2.replace(engine_soc_where="post", engine_soc_cut="pro_rata"),
        "strict_post_energy_first_2s": f2.replace(engine_soc_where="post", engine_soc_cut="energy_first"),
        "strict_post_as_first_2s": f2.replace(engine_soc_where="post", engine_soc_cut="as_first"),
    }


def _check_out(out: Path, data_dir: str) -> None:
    d = Path(data_dir).resolve()
    o = out.resolve()
    if o == d or d in o.parents:
        raise SystemExit("--out must be outside the data dir")
    repo = Path(__file__).resolve().parents[2]
    if o == repo or repo in o.parents:
        raise SystemExit("--out must be outside the repository (it holds data-derived files)")


# ---------------------------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------------------------


def _value(v: str):
    """A --variant value: number, true/false, or string."""
    if v.lower() in ("true", "false"):
        return v.lower() == "true"
    try:
        return float(v)
    except ValueError:
        return v


def parse_variant(spec: str) -> tuple[str, dict]:
    """``NAME:key=value,key=value`` -> (NAME, {key: value}) (FullParams overrides)."""
    name, _, rest = spec.partition(":")
    kv = {}
    for item in filter(None, rest.split(",")):
        k, v = item.split("=", 1)
        kv[k.strip()] = _value(v.strip())
    return name, kv


def cmd_plan(a) -> int:
    from bessbid.infoset import InfoSet
    from bessbid.strategy_full import FullParams, plan_month

    out = Path(a.out)
    _check_out(out, a.data_dir)
    cfg = load_config(a.config)
    base = load_strategy_options(a.config).get("full", {})
    if a.variant:  # several parameter sets planned in one process, sharing the forecast ladders
        if a.band is not None:
            raise SystemExit("--variant and --band cannot be combined")
        sets = [(n, FullParams.from_mapping({**base, **kv})) for n, kv in map(parse_variant, a.variant)]
        ds = io.load_all(a.data_dir, a.work_dir)
        for month in a.month:
            mcfg = cfg.replace(month=month)
            cache: dict = {}
            for name, params in sets:
                t0 = time.perf_counter()
                info = InfoSet.from_dataset(ds, mcfg)
                bids, frame, pinfo = plan_month(month, info, mcfg, params, cache=cache)
                info.assert_no_leak()
                pdir = out / "plans" / name
                pdir.mkdir(parents=True, exist_ok=True)
                to_table(bids).to_parquet(pdir / f"{month}.parquet")
                frame.to_csv(pdir / f"{month}.plan.csv")
                (pdir / f"{month}.info.json").write_text(json.dumps(pinfo, indent=2, default=str))
                print(f"{name} {month}: planned in {time.perf_counter() - t0:.0f}s", flush=True)
        return 0
    params = FullParams.from_mapping(base)
    lift = 0.0
    if a.band is not None:
        b = float(a.band)
        m = cfg.soc_margin_mwh
        cfg = cfg.replace(soc_min_frac=(b - m) / cfg.energy_mwh, initial_soc_frac=b / cfg.energy_mwh,
                          terminal_soc_frac=b / cfg.energy_mwh)
        # MW that lift the SOC from 50 to b in period 1 (sqrt convention), rounded up to 0.1 MW
        lift = math.ceil((b - 50.0) / (SQ * cfg.period_hours) * 10 - 1e-9) / 10
    ds = io.load_all(a.data_dir, a.work_dir)
    pdir = out / "plans" / a.name
    pdir.mkdir(parents=True, exist_ok=True)
    for month in a.month:
        t0 = time.perf_counter()
        mcfg = cfg.replace(month=month)
        info = InfoSet.from_dataset(ds, mcfg)
        bids, frame, pinfo = plan_month(month, info, mcfg, params)
        info.assert_no_leak()
        if lift:
            b0 = bids[0]
            x = sum(bd.mw for bd in b0.energy) - lift
            bids[0] = energy_fixed(b0.date, b0.period, x, Config(), regulation_mw="fill", tag="band_lift")
        to_table(bids).to_parquet(pdir / f"{month}.parquet")
        frame.to_csv(pdir / f"{month}.plan.csv")
        print(f"{a.name} {month}: planned in {time.perf_counter() - t0:.0f}s, lift {lift} MW", flush=True)
    (pdir / "meta.json").write_text(json.dumps({"config": a.config, "band": a.band, "lift_mw": lift,
                                                "params": params.__dict__ if hasattr(params, "__dict__") else str(params)},
                                               indent=2, default=str))
    return 0


# ---------------------------------------------------------------------------------------------
# probes
# ---------------------------------------------------------------------------------------------


def hold_table(month: str, target: float, cfg: Config, contingency: bool = False) -> pd.DataFrame:
    """Charge in period 1 to ``target`` MWh (sqrt convention), then Regulation 100."""
    need = (target - cfg.initial_soc_mwh) / (SQ * cfg.period_hours)
    out = []
    for s in month_slots(month):
        if need > 1e-9:
            c = min(need, cfg.power_mw)
            c = math.floor(c * 10 + 1e-9) / 10  # toward zero: never above the target
            need -= c
            if contingency:  # FAQ Q11: -c of Energy plus 100 + c of upward reserves
                out.append(PeriodBid(s.date, s.period, energy=(Band(cfg.charge_cap_price, -c),),
                                     contingency=(Band(cfg.as_floor_price, c),),
                                     regulation=(Band(cfg.as_floor_price, cfg.power_mw),)))
            else:
                out.append(energy_fixed(s.date, s.period, -c, cfg, regulation_mw="fill"))
        else:
            out.append(regulation_only(s.date, s.period, cfg))
    return to_table(out)


def r100c_table(tbl: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    """Regulation 100 and Contingency = |charge| in every charging period of a plan."""
    out = []
    for pb in from_table(tbl):
        c = -sum(b.mw for b in pb.energy if b.mw < 0)
        if c > 0:
            pb = PeriodBid(pb.date, pb.period, energy=pb.energy, primary=pb.primary,
                           contingency=(Band(cfg.as_floor_price, round(c + sum(b.mw for b in pb.contingency), 1)),),
                           regulation=(Band(cfg.as_floor_price, cfg.power_mw),))
        out.append(pb)
    return to_table(out)


def fill_table(tbl: pd.DataFrame, cfg: Config, form: str = "fill") -> pd.DataFrame:
    """A plan's energy with the largest reserve offer instead of the planned feasible one.

    ``form='fill'``: Regulation min(100, 100 - x) and, while charging, Contingency |x| (the
    most the offered-MW rule (12f) allows; the engine cuts it to what the SOC rows allow);
    ``form='r100mE'``: Regulation 100 - |x| and nothing else (the pre-FAQ offer form)."""
    out = []
    for pb in from_table(tbl):
        x = sum(b.mw for b in pb.energy)
        if form == "fill":
            reg = min(cfg.power_mw, cfg.power_mw - x)
            con = (Band(cfg.as_floor_price, round(-x, 1)),) if x < 0 else ()
        elif form == "r100mE":
            reg, con = cfg.power_mw - abs(x), ()
        else:
            raise ValueError(form)
        reg = math.floor(reg * 10 + 1e-9) / 10
        out.append(PeriodBid(pb.date, pb.period, energy=pb.energy, contingency=con,
                             regulation=(Band(cfg.as_floor_price, reg),) if reg > 0 else ()))
    return to_table(out)


# ---------------------------------------------------------------------------------------------
# matrix
# ---------------------------------------------------------------------------------------------


def cmd_matrix(a) -> int:
    out = Path(a.out)
    _check_out(out, a.data_dir)
    cfg = load_config(a.config)
    ds = io.load_all(a.data_dir, a.work_dir)
    md = MarketData.from_dataset(ds, start=cfg.stack_fit_start)
    tables: dict[str, dict[str, pd.DataFrame]] = {}
    pdirs = sorted(p for p in (out / "plans").glob("*") if p.is_dir()) if (out / "plans").exists() else []
    for p in pdirs:
        if a.strategies and p.name not in a.strategies:
            continue
        if all((p / f"{m}.parquet").exists() for m in a.month):
            tables[p.name] = {m: pd.read_parquet(p / f"{m}.parquet") for m in a.month}
    if not a.no_probes:
        tables["reg100"] = {m: to_table([regulation_only(s.date, s.period, cfg) for s in month_slots(m)])
                            for m in a.month}
        for x in (HOLD_TARGETS if a.holds is None else a.holds):
            tables[f"hold{x:g}"] = {m: hold_table(m, x, cfg) for m in a.month}
            tables[f"hold{x:g}_c"] = {m: hold_table(m, x, cfg, contingency=True) for m in a.month}
    for name in list(tables):
        if name == "default" or name.startswith("band"):
            tables[f"{name}_r100c"] = {m: r100c_table(t, cfg) for m, t in tables[name].items()}
        if name in (a.fill or ()):
            for form in ("fill", "r100mE"):
                tables[f"{name}_{form}"] = {m: fill_table(t, cfg, form) for m, t in tables[name].items()}
    if not a.no_probes:
        if not a.no_pf:
            pf_path = out / "plans_pf"
            pf_path.mkdir(parents=True, exist_ok=True)
            tables["pf_cap50"] = {}
            for m in a.month:
                fp = pf_path / f"{m}.parquet"
                if not fp.exists():
                    pb, _ = perfect_foresight_plan(m, md, cfg.replace(month=m), cap_mw=50.0)
                    to_table(pb).to_parquet(fp)
                tables["pf_cap50"][m] = pd.read_parquet(fp)
    vs = variants(cfg)
    if a.variants:
        vs = {k: v for k, v in vs.items() if k in a.variants}
    frames = []
    for pol, by_month in tables.items():
        t0 = time.perf_counter()
        df = compare_engines({pol: by_month}, md, cfg, vs, modes=tuple(a.mode), months=a.month)
        frames.append(df)
        print(f"{pol}: {time.perf_counter() - t0:.0f}s", flush=True)
        pd.concat(frames, ignore_index=True).to_csv(out / a.csv, index=False)
    res = pd.concat(frames, ignore_index=True)
    base = res[res["policy"] == "reg100"].set_index(["variant", "month", "mode"])["revenue_per_30d"]
    res["vs_reg100_per_30d"] = [r.revenue_per_30d - base.get((r.variant, r.month, r.mode), np.nan)
                                for r in res.itertuples()]
    res.to_csv(out / a.csv, index=False)
    allr = res[res["month"] == "ALL"]
    for mode in a.mode:
        piv = allr[allr["mode"] == mode].pivot(index="policy", columns="variant", values="revenue_per_30d")
        piv = piv[[v for v in vs if v in piv.columns]]
        with pd.option_context("display.width", 250, "display.max_columns", 20):
            print(f"\nrevenue per 30 days, {mode}")
            print(piv.round(0).to_string())
    print(f"-> {out / a.csv}")
    return 0


# ---------------------------------------------------------------------------------------------
# perfect foresight of the FAQ objective
# ---------------------------------------------------------------------------------------------


def faq_pf_ladder(month: str, data: MarketData, cfg: Config, levels, stack: str | None = "C") -> dict:
    """Realised ladder of a month: each period's *actual* stack, net demand and requirements
    cleared with the FAQ objective's offer at every energy level (the offer of
    ``planner.ValueModel`` with ``offer_mode='faq'``), generator ramp state chained along the
    no-BESS market from the first clearing period. Returns (n, n_levels) arrays E, P, C, R."""
    from bessbid.backtest import REQ_COLS
    from bessbid.engine import ClearingEngine
    from bessbid.planner import ValueModel

    eng = ClearingEngine(cfg, warm_start=False)
    vm = ValueModel.__new__(ValueModel)  # only its offer builder is used (no forecaster)
    vm.cfg, vm.offer_mode, vm.stack, vm.reg_price = cfg, "faq", stack, cfg.as_floor_price
    offers = [vm._offer(float(x)) for x in levels]
    cl = data.clearing.set_index("ts")
    ts = pd.DatetimeIndex([s.start for s in month_slots(month)])
    prev = None
    for t in cl.index[cl.index < ts[0]]:
        prev = eng.clear(data.stacks.period(int(data.stacks.index_of(t))), float(cl.at[t, "net_demand_mw"]),
                         cl.loc[t, REQ_COLS].to_numpy(float), prev).gen_e
    out = {k: np.zeros((len(ts), len(levels))) for k in ("E", "P", "C", "R")}
    for i, t in enumerate(ts):
        st = data.stacks.period(int(data.stacks.index_of(t)))
        nd = float(cl.at[t, "net_demand_mw"])
        rq = cl.loc[t, REQ_COLS].to_numpy(float)
        for j, o in enumerate(offers):
            r = eng.clear(st, nd, rq, prev, o)
            out["E"][i, j], out["P"][i, j], out["C"][i, j], out["R"][i, j] = r.E, r.P, r.C, r.R
        prev = eng.clear(st, nd, rq, prev).gen_e
    return out


def faq_pf_plan(month: str, lad: dict, cfg: Config, params) -> list[PeriodBid]:
    """Hindsight-optimal plan of the FAQ objective (Eq. (31)-(35)) on a realised ladder: the
    same action grid (charge <= ``charge_cap_mw``, discharge <= 100 MW in every period, no
    event bans, no guard), SOC margin, terminal SOC, ramp limit, reserve model and offers as
    :func:`bessbid.strategy_full.plan_month`. An upper bound, not a strategy."""
    from bessbid.planner import (NEG, FaqReserveModel, StageValues, dp_backward_ramp, dp_forward_ramp,
                                 ladder_prices, make_action_grid, ramp_active, terminal_values)
    from bessbid.soc import y_terminal_min
    from bessbid.strategy_full import _STACK, _faq_bids, plan_config

    p = params
    stack = _STACK[p.faq_stack]
    pc = plan_config(cfg, p)
    grid = make_action_grid(pc, max_charge_mw=p.charge_cap_mw,
                            max_discharge_mw=max(p.discharge_cap_mw, p.event_discharge_cap_mw),
                            y_step=p.y_step, charge_step_mw=p.charge_step_mw)
    lv = np.asarray(p.levels, float)
    Ex = ladder_prices(lad["E"], lv, grid.mw)
    piR = ladder_prices(lad["R"], lv, grid.mw)
    piK = ladder_prices(lad[stack], lv, grid.mw) if stack else np.zeros_like(piR)
    model = FaqReserveModel(grid, pc, p=p.p_reg_two_sided, offer=p.faq_offer, stack=stack is not None)
    F = StageValues(pc.period_hours * grid.mw[None, :] * Ex, piR, piK, model, pc.period_hours)
    ramp = pc.bess_ramp_mw if p.ramp_mw is None else p.ramp_mw
    if not ramp_active(ramp, pc):
        ramp = 2 * pc.power_mw  # no limit
    s0 = grid.state_of(pc.initial_soc_mwh)
    zero = int(np.where(grid.mw == 0)[0][0])
    V, pol = dp_backward_ramp(F, grid, None, terminal_values(grid, y_terminal_min(pc)), ramp, keep=[0])
    if V[0][s0, zero] <= NEG / 2:
        raise RuntimeError("no feasible perfect-foresight plan")
    acts, states = dp_forward_ramp(pol, grid, s0, zero)
    s_start = np.concatenate([[s0], states[:-1]])
    r_first = piR[np.arange(len(acts)), acts] >= piK[np.arange(len(acts)), acts]
    slots = month_slots(month)
    bids, _ = _faq_bids(slots, grid.mw[acts], s_start, acts, r_first, np.zeros(len(acts), bool), model, cfg, p,
                        np.array(["pf"] * len(acts), dtype=object))
    return bids


def cmd_pfplan(a) -> int:
    """Perfect-foresight FAQ plans (one per --variant) written as ``plans/<name>/<month>.parquet``."""
    from bessbid.strategy_full import _STACK, FullParams

    out = Path(a.out)
    _check_out(out, a.data_dir)
    cfg = load_config(a.config)
    base = load_strategy_options(a.config).get("full", {})
    sets = [(n, FullParams.from_mapping({**base, **kv})) for n, kv in map(parse_variant, a.variant)]
    ds = io.load_all(a.data_dir, a.work_dir)
    md = MarketData.from_dataset(ds, start=cfg.stack_fit_start)
    for month in a.month:
        mcfg = cfg.replace(month=month)
        ladders: dict = {}
        for name, params in sets:
            t0 = time.perf_counter()
            key = _STACK[params.faq_stack]
            if key not in ladders:
                ladders[key] = faq_pf_ladder(month, md, mcfg, params.levels, key)
            bids = faq_pf_plan(month, ladders[key], mcfg, params)
            pdir = out / "plans" / name
            pdir.mkdir(parents=True, exist_ok=True)
            to_table(bids).to_parquet(pdir / f"{month}.parquet")
            print(f"{name} {month}: perfect-foresight plan in {time.perf_counter() - t0:.0f}s", flush=True)
    return 0


# ---------------------------------------------------------------------------------------------
# November forecast market
# ---------------------------------------------------------------------------------------------


def november_market(ds, cfg: Config, month: str = "2026-11") -> MarketData:
    """The lead-2 h forecast market of a month: for each period T, the stack forecast and the
    net demand (T's own lead-2 h / 3 h pre-dispatch vintage, plus the expected outage) that
    the forecaster fitted at 00:00 the day before the month uses at T's gate, with the
    calendar's requirements. Its no-BESS prices (ramp chained from a cold start) serve as the
    taker prices."""
    from bessbid.engine import ClearingEngine, StackArrays
    from bessbid.forecast import Forecaster
    from bessbid.infoset import InfoSet

    mcfg = cfg.replace(month=month)
    info = InfoSet.from_dataset(ds, mcfg)
    Ts = pd.DatetimeIndex([s.start for s in month_slots(month)])
    fc = Forecaster(info, mcfg, nd_history_cap=True).fit(Ts[0] - pd.Timedelta(days=1))
    l2 = fc.lead2_many(Ts)
    arrs = {k: [] for k in ("e_q", "e_p", "p_q", "p_p", "c_q", "c_p", "r_q", "r_p", "av")}
    for T in Ts:
        sf = fc.stacks.forecast_stack(T, info.cutoff(T), float(l2.at[T, "outage"]))
        for k, v in zip(arrs, sf.lp_args()):
            arrs[k].append(np.asarray(v, float))
    F = arrs["av"][0].shape[0]
    st = StackArrays(ts=Ts.to_numpy(dtype="datetime64[ns]"), facilities=tuple(f"F{i}" for i in range(F)),
                     **{k: np.stack(v) for k, v in arrs.items()})
    cl = pd.DataFrame({"ts": Ts, "net_demand_mw": l2["nd_eff"].to_numpy(float),
                       "primary_requirement_mw": l2["req_P"].to_numpy(float),
                       "contingency_requirement_mw": l2["req_C"].to_numpy(float),
                       "regulation_requirement_mw": l2["req_R"].to_numpy(float)})
    eng = ClearingEngine(cfg)
    prev, pr = None, []
    for i in range(len(Ts)):
        r = eng.clear(st.period(i), cl.at[i, "net_demand_mw"],
                      cl.loc[i, ["primary_requirement_mw", "contingency_requirement_mw",
                                 "regulation_requirement_mw"]].to_numpy(float), prev)
        prev = r.gen_e
        pr.append((r.E, r.P, r.C, r.R))
    pr = np.array(pr)
    for j, c in enumerate(("energy_price_sgd_mwh", "primary_price_sgd_mwh_equiv", "contingency_price_sgd_mwh_equiv",
                           "regulation_price_sgd_mwh_equiv")):
        cl[c] = pr[:, j]
    return MarketData(st, cl)


def cmd_november(a) -> int:
    from bessbid.writer import read_back

    out = Path(a.out)
    _check_out(out, a.data_dir)
    cfg = load_config(a.config)
    ds = io.load_all(a.data_dir, a.work_dir)
    t0 = time.perf_counter()
    md = november_market(ds, cfg, a.month)
    print(f"forecast market built in {time.perf_counter() - t0:.0f}s", flush=True)
    tables = {"workbook": {a.month: read_back(a.bids)},
              "reg100": {a.month: to_table([regulation_only(s.date, s.period, cfg) for s in month_slots(a.month)])}}
    for x in HOLD_TARGETS:
        tables[f"hold{x:g}"] = {a.month: hold_table(a.month, x, cfg)}
    for spec in a.tables or ():  # name=path.parquet (a planned bid table of the month)
        name, path = spec.split("=", 1)
        tables[name] = {a.month: pd.read_parquet(path)}
        if name.startswith("band"):
            tables[f"{name}_r100c"] = {a.month: r100c_table(tables[name][a.month], cfg)}
        if name in (a.fill or ()):
            for form in ("fill", "r100mE"):
                tables[f"{name}_{form}"] = {a.month: fill_table(tables[name][a.month], cfg, form)}
    vs = variants(cfg)
    if a.variants:
        vs = {k: v for k, v in vs.items() if k in a.variants}
    res = compare_engines(tables, md, cfg, vs, modes=tuple(a.mode), months=[a.month], baseline="reg100")
    res.to_csv(out / a.csv, index=False)
    allr = res[res["month"] == "ALL"]
    for mode in a.mode:
        piv = allr[allr["mode"] == mode].pivot(index="policy", columns="variant", values="revenue")
        with pd.option_context("display.width", 250, "display.max_columns", 20):
            print(f"\nNovember revenue on the forecast market, {mode}")
            print(piv[[v for v in vs if v in piv.columns]].round(0).to_string())
    print(f"-> {out / a.csv}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("plan", cmd_plan), ("pfplan", cmd_pfplan), ("matrix", cmd_matrix), ("november", cmd_november)):
        p = sub.add_parser(name)
        p.add_argument("--data-dir", required=True)
        p.add_argument("--work-dir", required=True)
        p.add_argument("--out", required=True)
        p.add_argument("--config", default=None)
        p.set_defaults(func=fn)
        if name == "plan":
            p.add_argument("--name", required=True)
            p.add_argument("--band", type=float, default=None)
            p.add_argument("--variant", action="append", default=None,
                           help="NAME:key=value,... FullParams overrides; repeatable (shares the ladders)")
            p.add_argument("--month", nargs="+", default=list(PSEUDO_MONTHS))
        elif name == "pfplan":
            p.add_argument("--variant", action="append", required=True,
                           help="NAME:key=value,... FullParams overrides; repeatable (shares the ladder)")
            p.add_argument("--month", nargs="+", default=list(PSEUDO_MONTHS))
        elif name == "matrix":
            p.add_argument("--month", nargs="+", default=list(PSEUDO_MONTHS))
            p.add_argument("--mode", nargs="+", default=["maker", "taker"])
            p.add_argument("--strategies", nargs="*", default=None)
            p.add_argument("--variants", nargs="*", default=None)
            p.add_argument("--no-probes", action="store_true")
            p.add_argument("--no-pf", action="store_true")
            p.add_argument("--fill", nargs="*", default=None,
                           help="planned strategies also settled with the largest reserve offer "
                                "(<name>_fill) and with Regulation 100 - |x| (<name>_r100mE)")
            p.add_argument("--holds", nargs="*", type=float, default=None,
                           help="SOC targets of the hold probes (default: all of HOLD_TARGETS)")
            p.add_argument("--csv", default="faq_matrix.csv")
        else:
            p.add_argument("--bids", required=True)
            p.add_argument("--month", default="2026-11")
            p.add_argument("--mode", nargs="+", default=["maker", "taker"])
            p.add_argument("--csv", default="faq_november.csv")
            p.add_argument("--tables", nargs="*", default=None, help="extra bid tables as name=path.parquet")
            p.add_argument("--fill", nargs="*", default=None,
                           help="extra tables also settled with the largest reserve offer and with Regulation 100 - |x|")
            p.add_argument("--variants", nargs="*", default=None)
    a = ap.parse_args(argv)
    return int(a.func(a) or 0)


if __name__ == "__main__":
    sys.exit(main())
