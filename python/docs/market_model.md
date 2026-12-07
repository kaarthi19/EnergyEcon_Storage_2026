# Market engine, backtest and price forecasts

The equations of the clearing LP are in [`formulation.md`](formulation.md) (Eq. (1)-(11)).

## Market engine and backtest

### `engine.py`: exact replica of EMA's clearing

One LP per 30-minute period, solved with HiGHS (`highspy`) directly:

- It minimises offer cost.
- Energy balance: generation + unserved + BESS discharge - BESS charge = `net_demand_mw`.
  The energy price is the dual of this row.
- Reserve rows: offered + shortfall >= requirement. Shortfalls are uncapped and priced at 750
  (P), 1000 (C) and 1200 (R). VoLL is 4500, an assumption, since energy was never unserved.
- Per unit: e + p + c + r <= `available_mw`. Reserve caps are the reserve `offered_mw`.
- Energy ramp-up: e(t) <= e(t-1) + 0.42 x `available_mw`(t). It is applied by clipping bands
  in merit order, which is the same LP as an explicit ramp row.
- Inputs must be finite: a NaN or infinite stack value, net demand, requirement or BESS
  band raises `EngineError`, as does any model update HiGHS rejects (a NaN used to be
  ignored silently, leaving the previous period's bounds in place).

**BESS offers** enter as RC383 bands:
- discharge (MW > 0) is supply at its offer price;
- charge (MW < 0) is a demand bid, cleared when the price is below the offer;
- reserve bands are supply at their price.

The engine also applies two physical joint rows: discharge + P + C + R <= 100 and
charge + R <= 100 (`bess_pmax`). The bid builders separately enforce the stricter
offered-MW rule (|energy| + all AS <= 100). For our own bids, therefore, these rows never
bind.

**Price-taker awards.** `price_taker_clear(offer, prices, tie=)` awards the bands that are in
the money. With the default `tie='strict'` (RC383 wording), a band offered exactly at the
price does not clear; `'inclusive'` clears it. If the joint rows would be exceeded, MW go to
the largest margins first.

**Speed.** One model per (facilities, bands) shape is reused: each call changes bounds,
costs and row bounds and warm-starts the simplex. A solve takes about 0.4 ms. With
`warm_start=False` the results do not depend on solve history.

**Replication** (`replicate(stacks, clearing)`): all 5904 training periods, Jul 1 - Oct 31,
cold start Jul 1, ramp chained as EMA did. Runtime is 2.3 s.

| Price | MAE | Max error |
|---|---|---|
| E | 0.0003 | 0.0019 |
| P | 0.0003 | 0.0020 |
| C | 0.0003 | 0.0020 |
| R | 0.0004 | 0.0018 |

Unmet reserve MW agree to within 0.002. BESS insertion matches the Phase A engine to 1e-12.

### `backtest.py`: EMA-replica evaluator

```python
from bessbid import io
from bessbid.backtest import MarketData, simulate, run_months
md = MarketData.from_dataset(io.load_all(data_dir, work_dir), start="2026-07-01")
r = simulate(bid_table, "2026-10", md, mode="maker", convention="sqrt", soc_policy="clip")
r.frame     # one row per period: prices, awards, revenue by product, SOC (+ per convention)
r.summary   # totals, revenue per 30 days, SOC min/max/final, breaches, clips, rejections
```

**Modes.**
- `maker`: our offers inside the LP, with actual stacks, net demand and requirements. The
  ramp state is chained from a cold start on Jul 1. `ramp='baseline'` instead chains the
  no-BESS dispatch (the Phase A convention).
- `taker`: actual training prices, with `price_taker_clear` awards.

**SOC.** SOC starts at 50 MWh and moves by 0.5 h x (eta_c x charge - discharge / eta_d).
`convention` is `'sqrt'`, `'charge'`, `'discharge'` or an (eta_c, eta_d) pair. When a period
would leave 5-95 MWh, `soc_policy` decides what happens:
- `none`: report the breach;
- `clip`: trim the energy offer to what SOC allows, before clearing;
- `reject`: drop that period's energy offer and keep its reserves.

Every run also reports the SOC path of the realised dispatch under all three conventions.

**Settlement.**
- Energy: price x (discharge - charge) x 0.5 h, so charging costs money.
- Reserves: price x MW x 0.5 h.

**Golden numbers** (regulation-only, 100 MW at 0.01 (identical at 0.00), sqrt convention):

| Window | Maker (re-cleared) | Taker (actual prices) |
|---|---|---|
| October | 2.0582 M per 30 days (2.1268 M for the 31 days) | 2.4062 M per 30 days |
| Jul-Oct | 1,415,911 per 30 days | 1,575,608 per 30 days |

These equal the Phase A values exactly. Pseudo-Novembers are Aug, Sep and Oct
(`PSEUDO_MONTHS`). A whole month runs in about 2.5 s as maker (of which about 1.8 s is the
ramp warm-up from Jul 1) and about 0.1 s as taker.

```bash
python -m bessbid backtest --data-dir D --work-dir W --strategy regulation \
    --month 2026-08 2026-09 2026-10 --mode both --convention all --soc-policy clip
python -m bessbid backtest --data-dir D --work-dir W --bids some_october_bids.xlsx --month 2026-10
```

The summary goes to stdout and to `<work>/backtest_<label>.json`.

## EMA's FAQ engine

EMA's FAQ of 4 Dec 2026 describes its evaluation engine more closely than the hackathon
rules did. The replica can now simulate it; the equations are (7f)–(8f) and (24)–(30) of
[`formulation.md`](formulation.md). All of it is off by default (`Config.engine_*`), so the
pre-FAQ engine and every earlier number reproduce exactly (Regulation only, October:
2,058,188.5 per 30 days; full strategy Aug-Oct: 1,595,718 maker).

| Rule | FAQ | Option | Values (default first) |
|---|---|---|---|
| BESS capacity rows | Q11, Q12 | `engine_capacity` | `physical` (Eq. (7)-(8)); `faq_signed`: discharge − charge + P + C + R <= 100, each direction <= 100, one direction only |
| SOC limits the schedule | Q8, Q9 | `engine_soc` | `none`; `faq`: caps (24)-(27) from the SOC at the period start, SOC carried from the cleared schedule (29) |
| form of the upward cap | Q8 | `engine_soc_form` | `strict` (× η_d), `no_eta` (Q8's "before discharge efficiency"), `net` (a charge offsets, Q11) |
| two-sided Regulation | Q8 (not excluded), RC390 D.19A.4 | `engine_reg_down` | `false`; `true` (reading `faq_2s`): also η_c (charge + R) − discharge / η_d <= (95 − SOC) / h, Eq. (27d) |
| where the caps act | Q9 | `engine_soc_where` | `in_lp` (LP rows, prices reflect them); `post` (cut after clearing, settle at the cleared prices) |
| order of the `post` cut | Q9 | `engine_soc_cut` | `pro_rata`, `energy_first`, `as_first` |
| ties | Q16 | `engine_tie` | `lp`; `strict`: a BESS band at exactly the price does not clear, the period is re-cleared |
| efficiency | Q7 | `--convention` | the FAQ engine is run with `sqrt` (η_c = η_d = 0.922) |
| settlement | Q4 | — | unchanged: π_E (dis − chg) h + Σ π_k MW_k h on the final quantities (30) |
| price bounds | Q14 | `validate --faq` | offer prices in [0, 4500] S$/MWh; our prices (0.01, 3000) comply |

`engine.faq_config(cfg, two_sided=True)` (CLI `--engine faq_2s`) adds the down-side Regulation
row; `evaluate --engine faq_both` reports both readings. `engine.faq_config(cfg)` (CLI `--engine faq`) turns on `faq_signed`, `faq` and `strict`
ties and keeps the form, placement and cut order of the config (default: `strict`,
`in_lp`, `pro_rata`, the **reference variant**). In maker mode with `in_lp`, the LP decides
what to cut when the cap binds; it keeps the energy (which displaces dearer generation) and
cuts Regulation. In taker mode `in_lp` is the surplus-maximising award at the fixed prices.
Per period the backtest frame reports the caps, the MW cut per product (`cut_dis`,
`cut_chg`, `cut_P`, `cut_C`, `cut_R`: awards without the caps minus awards with them; with
`in_lp` the period is re-cleared without the caps only when the offer could exceed them)
and the start-of-period SOC; the summary adds the totals (`cut_*_mw` in MW × periods,
`cut_periods`) and the SOC range.

```bash
python -m bessbid backtest --data-dir D --work-dir W --strategy regulation --engine faq \
    --month 2026-08 2026-09 2026-10 --mode both --convention sqrt [--soc-form net] [--soc-where post --soc-cut energy_first]
python -m bessbid evaluate --data-dir D --work-dir W --engine faq --no-pf   # both engines side by side
python scripts/faq_engine_matrix.py plan|matrix|november ...              # the tables below
```

### Aug-Oct walk-forward under the FAQ engine

Revenue per 30 days in thousand S$, maker, Aug-Oct (92 days). In brackets: the average MW
cut by the SOC caps per period / the periods with a cut per 30 days. `old` = the pre-FAQ
engine; `cap_only` = the signed capacity rows and strict ties without SOC caps. Every
strategy was planned as before (pre-FAQ assumptions; EMA's stack publication rule); only
the settlement changes. `scripts/faq_engine_matrix.py` reproduces it.

| Strategy | old | cap_only | **strict, in_lp** | no_eta, in_lp | net, in_lp | strict, post, pro rata | strict, post, energy first | strict, post, AS first |
|---|---|---|---|---|---|---|---|---|
| Regulation 100 MW (fallback) | 1,480.8 | 1,480.8 | **1,230.1** (17.0/1440) | 1,333.8 (10.0/1440) | 1,230.1 (17.0/1440) | 1,228.7 (17.0/1440) | 1,228.7 (17.0/1440) | 1,228.7 (17.0/1440) |
| full (current submission) | 1,595.7 | 1,595.7 | **926.0** (40.3/776) | 940.3 (39.3/758) | 934.7 (39.4/755) | 1,110.6 (27.6/775) | 1,254.6 (18.3/765) | 915.6 (40.3/776) |
| S3 physical + Contingency | 1,617.0 | 1,617.0 | **934.5** (42.2/805) | 949.7 (41.1/791) | 949.4 (40.3/776) | 1,121.7 (28.8/807) | 1,269.1 (19.1/797) | 922.6 (42.2/805) |
| S4 sqrt efficiency | 1,602.6 | 1,602.6 | **889.9** (42.5/778) | 901.9 (41.7/763) | 899.3 (41.5/756) | 1,070.5 (30.0/793) | 1,216.7 (19.8/791) | 884.5 (42.5/778) |
| S7 Regulation sustain, planned | 1,216.2 | 1,216.2 | **1,215.5** (0.1/9) | 1,215.8 (0.0/7) | 1,216.2 (0.0/0) | 1,215.5 (0.1/9) | 1,215.5 (0.1/9) | 1,215.5 (0.1/9) |
| S2 robust (caps 20, margin 12) | 1,568.4 | 1,568.4 | **1,034.0** (32.2/812) | 1,066.6 (30.3/795) | 1,043.8 (31.1/778) | 1,283.6 (15.9/717) | 1,410.2 (7.8/705) | 1,014.7 (32.2/812) |
| perfect foresight, cap 50 (old-engine values) | 1,654.1 | 1,654.1 | **989.9** (36.7/725) | 1,005.9 (35.7/705) | 1,013.1 (35.9/701) | 1,188.6 (24.5/716) | 1,318.3 (16.7/689) | 990.4 (36.7/725) |
| *probe* hold 60 MWh, Regulation 100 | 1,478.2 | 1,478.2 | **1,478.2** (0/0) | 1,478.2 (0/0) | 1,478.2 (0/0) | 1,478.2 (0/0) | 1,478.2 (0/0) | 1,478.2 (0/0) |
| *probe* hold 70 / 80 / 90 / 95 MWh | 1,475.7 / 1,473.1 / 1,470.5 / 1,469.1 | same | **same** (0/0) | same | same | same | same | same |
| *probe* full strategy in SOC band [55, 93] | 1,536.2 | 1,536.2 | **1,480.8** (3.3/620) | 1,536.2 (0/0) | 1,481.0 (3.3/614) | 1,481.6 (3.2/620) | 1,498.7 (2.2/604) | 1,480.5 (3.3/620) |
| *probe* full strategy in SOC band [60, 93] | 1,527.5 | 1,527.5 | **1,527.5** (0/0) | 1,527.5 (0/0) | 1,527.5 (0/0) | 1,527.5 (0/0) | 1,527.5 (0/0) | 1,527.5 (0/0) |
| *probe* band [60, 93] + Contingency = charge MW on Regulation 100 | 1,536.2 | 1,547.7 | **1,544.0** (0.5/60) | 1,546.1 (0.2/34) | 1,547.6 (0.0/1) | 1,543.0 (0.5/60) | 1,543.0 (0.5/60) | 1,543.0 (0.5/60) |
| *probe* full strategy in SOC band [70, 93] | 1,510.6 | 1,510.6 | **1,510.6** (0/0) | 1,510.6 (0/0) | 1,510.6 (0/0) | 1,510.6 (0/0) | 1,510.6 (0/0) | 1,510.6 (0/0) |
| *probe* full + Contingency = charge MW on Regulation 100 | 1,617.0 | 1,645.1 | **940.0** (44.8/824) | 956.5 (43.6/812) | 962.7 (42.2/805) | 1,128.2 (31.3/824) | 1,275.5 (21.6/815) | 927.1 (44.8/824) |

Taker (actual prices) gives the same ranking: Regulation only 1,625.5 old / 1,348.7 strict
in_lp; full 1,755.3 / 979.1; hold 60 MWh 1,622.9 / 1,622.9; band [60, 93] 1,675.1 /
1,675.1; band [60, 93] + Contingency 1,683.9 / 1,692.0.

The probes are bid tables built by the script: *hold X* charges at 3000 in period 1 to X MWh
(sqrt convention), then offers Regulation 100 at 0.01 only; zero activation keeps the SOC at
X. In the charging period the probe offers Regulation 100 under the FAQ offered-MW rule
(`capacity_rule = "faq"`, Q11; the charge counts negatively), and 100 minus the charge under
the pre-FAQ strict rule; the table above was built under the strict rule, the table in the
next subsection under the FAQ rule. *band [B, 93]* is the full strategy
planned with SOC limits [B, 95] and a 2 MWh margin (soc_min_frac = (B − 2)/100, initial and
terminal SOC B) plus an extra charge in period 1 that lifts the real SOC from 50 to B MWh;
everything else is the default (all three efficiency conventions, 50 MW caps, ramp 42 MW).
*+ Contingency* raises Regulation to 100 MW and adds Contingency equal to the charge MW in
every charging period (offered net sum 100, FAQ Q11; not allowed by our strict offered-MW
rule).

**What the numbers say.**

- *The SOC cap, not the capacity rows, is what matters.* The signed rows alone change
  nothing for our bids (`cap_only` = `old`), except where reserves are stacked on a charge.
- *Regulation only loses 17 %.* At 50 MWh the strict cap is 45 × 0.922 / 0.5 = 83.0 MW, so
  17 MW of Regulation is cut in every period: -250.7k per 30 days (no_eta: 90 MW, -147.0k).
  Our cut Regulation is replaced by generator Regulation at almost the same price, so the
  loss is nearly proportional (October: 2,058.2k → 1,709.2k, × 0.830 against a cap ratio
  of 0.830).
- *The current full strategy collapses* to 926.0k (-669.7k, -42 %), below Regulation only.
  Its SOC averages 48 MWh and reaches 10.4 MWh, so in 776 periods per 30 days (54 %) the cap
  cuts on average 40 MW of Regulation (in `in_lp` the LP keeps the energy, which displaces
  dearer generation). Every variant loses at least 341k; `post` with energy first loses the
  least (1,254.6k) because cutting the discharge keeps the SOC up for later periods, while
  `as_first` and `in_lp` drain it. The perfect-foresight plan of the old engine collapses the
  same way (989.9k): with these rules the old objective is wrong, not the forecast.
- *The value is in keeping the SOC above 59.2 MWh.* With S ≥ 5 + 100 × 0.5 / 0.922 = 59.2 MWh
  at every period start, 100 MW of discharge plus Regulation is not cut under any of the
  one-sided variants above (the two-sided row (27d) cuts Regulation at this SOC; see the
  next subsection).
  Charging 10 MWh in period 1 and then offering Regulation 100 (hold 60) earns 1,478.2k:
  +248.1k over Regulation only, for a charge that costs 2.6k. Holding higher costs about
  2.6k per 10 MWh and earns nothing more.
- *Energy arbitrage inside the band still pays.* The full strategy planned inside [60, 93]
  earns 1,527.5k under every variant: +49.3k over hold 60 (energy +83.4k, Regulation -34.1k
  as energy MW displace it), +601.5k over the current plan and +297.4k over Regulation only
  under the reference engine. The unrestricted range was worth +114.9k under the old engine,
  so the floor costs about 66k of arbitrage and saves about 600k of Regulation. [70, 93]
  earns 1,510.6k (-16.9k); [55, 93] earns more under the old engine and no_eta (1,536.2k,
  +8.7k) but is cut in 620 periods per 30 days under strict and net (1,480.8k, -46.7k).
  So a band floor at the strict threshold is the robust choice: it gives the same revenue
  under all ten variants.
- *Reserves on top of charging* (FAQ Q11) add +16.4k (strict, in_lp) to +20.0k (net,
  in_lp; cap_only +20.1k) on the [60, 93] band. Under strict the cap cuts some of that
  Contingency, since 100 + charge MW of upward capacity needs S ≥ 59.2 + 0.54 × charge MW.
- *Taker and maker agree*. Strict ties and the one-direction re-clear never fired in any
  run (no BESS band was marginal, and no bid offers both directions).

### The FAQ-aware plans under every variant (7 Dec 2026)

The strategies above were planned for the pre-FAQ engine. The FAQ-aware plans
([`strategy.md`](strategy.md), "FAQ-aware strategy") were settled under the same variants
plus the two-sided Regulation row (`_2s`, Eq. (27d)); `scripts/faq_engine_matrix.py
matrix` reproduces the table (Aug-Oct, maker, per 30 days, thousand S$; m = SOC margin of
the plan; p = weight of the two-sided reading):

| Strategy | old | strict, in_lp | no_eta | net | post pro rata | post energy first | post AS first | strict, in_lp, 2s | post pro rata, 2s | post energy first, 2s | post AS first, 2s |
|---|---|---|---|---|---|---|---|---|---|---|---|
| **max-min, m = 0 (default)** | 1,415.4 | **1,423.1** | 1,423.1 | 1,423.1 | 1,423.1 | 1,423.1 | 1,423.1 | **1,423.1** | 1,423.1 | 1,423.1 | 1,423.1 |
| p = 0, m = 0 (`faq_one_sided.toml`) | 1,547.0 | 1,562.5 | 1,562.5 | 1,562.5 | 1,562.5 | 1,562.5 | 1,562.5 | 796.0 | 980.1 | 1,083.4 | 794.0 |
| p = 0.25, m = 0.5 | 1,512.7 | 1,526.3 | 1,526.3 | 1,526.3 | 1,526.3 | 1,526.3 | 1,526.3 | 1,042.9 | 999.2 | 1,044.0 | 1,041.2 |
| p = 0.5, m = 0.5 | 1,390.2 | 1,395.6 | 1,395.6 | 1,395.6 | 1,395.6 | 1,395.6 | 1,395.6 | 1,256.7 | 1,083.0 | 1,158.5 | 1,256.0 |
| p = 1, m = 0.5 | 1,323.8 | 1,325.0 | 1,325.0 | 1,325.0 | 1,325.0 | 1,325.0 | 1,325.0 | 1,308.1 | 1,206.3 | 1,249.8 | 1,306.7 |
| Regulation 100 MW | 1,480.8 | 1,230.1 | 1,333.8 | 1,230.1 | 1,228.7 | 1,228.7 | 1,228.7 | 1,230.1 | 1,228.7 | 1,228.7 | 1,228.7 |
| *probe* hold 60 MWh | 1,478.2 | 1,478.3 | 1,478.3 | 1,478.4 | 1,478.3 | 1,478.3 | 1,478.3 | 1,125.0 | 1,144.7 | 1,227.1 | 1,123.3 |
| *probe* hold 53.65 MWh | 1,479.9 | 1,328.3 | 1,440.0 | 1,328.4 | 1,327.2 | 1,327.2 | 1,327.2 | 1,328.3 | 1,327.2 | 1,327.2 | 1,327.2 |
| *probe* band [60, 93] | 1,527.5 | 1,527.6 | 1,527.6 | 1,527.7 | 1,527.6 | 1,527.6 | 1,527.6 | 793.5 | 1,004.5 | 1,075.8 | 790.3 |

In the `post energy first, 2s` column the hold-60 probe's period-1 offer (a 21.6 MW charge
plus Regulation 100, i.e. 121.6 MW against the 97.6 MW the down row allows at 50 MWh) loses
its whole charge, so the SOC stays at 50 MWh: that figure (1,227.1k) does not measure
holding 60 MWh and is close to Regulation only (1,228.7k).

`no_eta` and `net` with the two-sided row give the same as `strict, in_lp, 2s` for every
FAQ plan. At the planned efficiency η = √0.85 the max-min plan is cut in no period under
any of the twelve FAQ variants of the table, nor under three further forms settled by an
independent replica: `no_eta` and `net` with the two-sided row applied after clearing
(pro-rata cut) and the RC390 D.19A form of both rows (1,423.1k under each). The bid tables
have little slack, however (at least 0.076 MW on the upward cap and 0.017 MW on the down
row (27d) in every month), so a slightly lower engine efficiency produces small cuts:

- *η = 0.922* (Q7 to the letter, "approximately 92.20 %"): no cut under the one-sided
  variants (1,423.1k); under the two-sided row in the LP, Regulation is cut in 4,033 of the
  4,416 Aug-Oct periods by 0.09 MW on average (357 MW-periods in total), 1,422.0k (−1.1k
  per 30 days); after clearing with the pro-rata cut, 1,423.0k.
- *η = 0.9215* (stress): the strict upward cap in the LP cuts 3,317 periods (2,594
  MW-periods, mostly Contingency), 1,416.2k (−6.9k) under both readings; the energy-first
  and pro-rata two-sided `post` variants give 1,421.2k and 1,418.0k. The month then ends at
  48.9-49.4 MWh instead of 50 MWh. The plan with m = 0.5 MWh earns less under the same
  stress (1,413.9k), so m = 0 remains the better choice.

*A physical reading of the down row.* (27d) credits a discharge d with d/η² of headroom.
If the engine instead counted the net power a discharging battery takes in when
Regulation-down is activated, R − d, the row would be g − d + R ≤ (95 − S)/(η h), which is
tighter in discharge periods. Our engine does not implement this form and the planner does
not use it. Settled by the independent replica, it cuts the max-min plan (m = 0) in about
75 periods per 30 days (3.2 MW on average): 1,420.9k (−2.2k per 30 days; taker −2.5k;
m = 0.5: 1,413.1k, −1.5k). The November workbook would be cut in 45 of its 55 discharge
periods, by at most 7.18 MW (3.43 MW on average). The p = 0 plan earns 792.4k under this
reading, so the decision is unchanged. Under the two-sided reading a high SOC
costs Regulation (hold 60 MWh loses 353k against the one-sided reading); the max-min plan
keeps the SOC near 64 MWh on average but offers Contingency instead of Regulation where
the down row binds. The decision table, perfect-foresight bounds and sensitivities are in
[`strategy.md`](strategy.md), "Decision evaluation".

### November on its lead-2 h forecast market

`scripts/faq_engine_matrix.py november` builds November's market from what the
forecaster fitted at Oct 31 00:00 uses at each period's gate (stack forecast, T's own
lead-2 h net-demand vintage plus the expected outage, the calendar's requirements) and
clears the current workbook (`d45c6e74...`) and the probes in it. Revenue for the 30 days
of November, thousand S$:

| Policy | old maker | strict, in_lp maker | net, in_lp maker | strict, post, energy first maker | old taker | strict, in_lp taker |
|---|---|---|---|---|---|---|
| Regulation 100 MW | 1,204.2 | 1,000.2 | 1,000.2 | 999.2 | 1,293.0 | 1,072.9 |
| current workbook (full) | 1,300.8 | 770.2 | 779.8 | 1,025.3 | 1,403.4 | 819.4 |
| hold 60 MWh | 1,200.9 | 1,200.9 | 1,200.9 | 1,200.9 | 1,289.7 | 1,289.7 |
| band [60, 93], planned for November | 1,243.8 | 1,243.8 | 1,243.8 | 1,243.8 | 1,333.4 | 1,333.4 |
| band [60, 93] + Contingency on charge | 1,252.2 | 1,259.7 | 1,263.4 | 1,258.7 | 1,341.9 | 1,349.5 |

The FAQ-aware default workbook (max-min, m = 0, `66a433c3...`) earns 1,146.3k under every
one- and two-sided FAQ variant (1,141.6k under the old engine; taker 1,229.4k), the
one-sided scenario workbook (`72fabb62...`) 1,285.6k one-sided and 622.5k two-sided.

Under the old engine the workbook's uplift on this market is +96.6k (maker), as measured
before the notice (+96.7k). Under the reference FAQ engine the workbook makes 770.2k:
-230.0k against Regulation only and -473.6k against the band-[60, 93] plan. The workbook
cuts 43.5 MW on average in 839 of 1440 periods; its start-of-period SOC averages 45.6 MWh.

## Price forecasts

Prices are forecast structurally, the way EMA clears them: a forecast offer stack, forecast
net demand and the event calendar go through the clearing LP (`engine.py`, cold-started so a
forecast never depends on earlier solves).

- **Calendar** (`calendar.py`). Learned at a cut from the known-outage state in
  pre-dispatch rows issued by then: outage onsets are explained greedily by periodic cycles
  (time of day, period in days, anchor); each cycle's duration is the candidate that best
  reproduces the observed states and its event MW is the median onset jump. The raised
  contingency requirement and the demand surge are windows relative to a cycle, learned from
  training clearing rows that ended by the cut. Nothing is hard-coded. On EMA's data the
  calendar learned from data up to Jul 28 already classifies every training and November
  known-outage state above 400 MW with 0 exceptions.
- **Net demand** (`netdemand.py`). Lead forecast: T's own lead-2 h vintage, else lead 3 h,
  `load - solar` with forecast solar set to zero in periods of the day where training solar
  was always zero. Day-ahead: mean of the same period over the last 4 days of the same day
  type, outside surge windows, plus the learned surge. Under the strict reading
  (`Config.strict_predispatch`) the history is training actual net demand; otherwise it is
  the lead-0.5 h vintages of past periods. The hour-of-day bias correction exists
  (`bias_correction=True`) but is off: it made lead-2 h error slightly worse.
- **Stack** (`stackmodel.py`). log price = base(unit, band, period of day) + factor; the
  factor is regressed on stack outage MW and weekend. The forecast for T blends the 7 most
  recent published stacks for T's period of day (a stack is published at its period + 28 d
  and must be published by the decision time, so the same period of day lags 29+ days at a
  period's gate and 30 days, 29 for 00:00, in the day-ahead plan made at 00:00 the day before),
  normalised to zero outage and weekday, rescaled to T's expected outage and day type, with
  outaged units restored. Stack periods that are exact copies of a published period 28 days
  later (EMA's June files) are left out of the fit.
- **Forecasts** (`forecast.py`). `lead2(T)`: decision `T - 65 min`; expected outage = the
  vintage's known outage moved forward with the calendar. `day_ahead(day)`: decision 00:00
  the day before (any decision time can be given). `scenarios(...)`: net-demand error nodes
  (and event MW x 0.87/1/1.13 day-ahead in event windows) through the LP, times whole-day
  empirical log-residual blocks of the same regime from a walk-forward residual library;
  gives means, quantiles, P(spike) and price paths. Every forecast checks its decision time
  against the fit cut and writes an audit entry.

Walk-forward accuracy, Aug-Oct, monthly refits at 00:00 the day before each month (MAE in
SGD/MWh; spike = price > 400; measured under the pre-notice stack publication reading,
ts + 28 d 8 h, not re-measured under EMA's ts + 28 d):

| | Energy MAE | Primary | Contingency | Regulation | Energy spike precision / recall |
|---|---|---|---|---|---|
| lead 2 h | 18.8 | 1.27 | 1.80 | 2.27 | 0.74 / 0.97 |
| day-ahead, strict reading | 23.1 | 2.45 | 3.08 | 3.55 | 0.70 / 0.93 |
| day-ahead, broad reading | 22.1 | 1.95 | 2.53 | 3.00 | 0.72 / 0.96 |

Scenario ensembles (Sep-Oct, residual library from Aug 1): q10/q50/q90 coverage
0.06-0.10 / 0.42-0.48 / 0.82-0.87; P(energy spike) >= 0.5 has precision/recall 0.78/0.97
(lead 2 h) and 0.64/0.99 (day-ahead).

```bash
# a month of forecasts (lead 2 h, day-ahead, month-ahead, ensembles) into the work dir
python -m bessbid.forecast --data-dir D --work-dir W --month 2026-11
```

The output (`<work>/forecasts_<month>.parquet`, a daily CSV and a JSON summary) is derived
from EMA's data and stays in the work dir.
