# bessbid: bid generator for EMA's BESS bidding hackathon

`bessbid` is our team's entry to the Energy Market Authority of Singapore (EMA) BESS bidding
hackathon. It turns EMA's competition data into a November 2026 bid schedule in EMA's Excel
template, and the code reproduces that schedule. The battery is EMA's hypothetical 100 MW /
100 MWh BESS: SOC 5-95 %, 85 % round trip, 50 % SOC at the start of Nov 1, 30-minute
periods. It bids in four products: Energy, Primary Reserve, Contingency Reserve and
Regulation.

The strategy in one paragraph: every period offers reserves at a price that always clears,
on top of a planned energy schedule offered as fixed quantities that always clear, so the
SOC path is known without feedback from EMA. A dynamic programme over SOC sets the energy
from structural price forecasts that include our own price impact (the forecast offer stack
is cleared by a replica of EMA's clearing LP with our offer inside), and values, at every
start-of-period SOC, the Regulation and Contingency that EMA's engine would schedule there
under its FAQ of 4 Dec 2026: discharge and reserves limited by the energy above 5 % (Q8/Q9),
a charge counted negatively in the 100 MW rule (Q11/Q12), √0.85 efficiency each way (Q7).
Because the FAQ leaves open whether Regulation is also limited by the headroom below 95 %,
the default plan (`p_reg_two_sided = "maxmin"`) offers only what both readings schedule, so
neither reading cuts any offer at the planned efficiency √0.85 (a slightly lower engine
efficiency causes small cuts; see [`docs/strategy.md`](docs/strategy.md), "Caveats"). In walk-forward tests on August-October (maker) it earns
1,423.1k S$ per 30 days under every variant of EMA's FAQ engine we could construct,
against 1,230.1k for Regulation only and 926.0k for the pre-FAQ plan; if EMA confirms the
one-sided reading, `config/scenarios/faq_one_sided.toml` (`p_reg_two_sided = 0`) earns
1,562.5k (but 796.0k under the two-sided one). The decision table behind this choice is in
[`docs/strategy.md`](docs/strategy.md), "Decision evaluation". The full
strategy description is in [`docs/strategy.md`](docs/strategy.md).

The code is released under the MIT licence and archived on Zenodo; see Citation below. No
competition data, and nothing derived from it, is stored in this repository (hackathon
clause 21).

## Quick start

You need Python 3.10 or newer and EMA's data folder. Run these commands from a checkout of
this repository. They were tested verbatim in a fresh virtual environment, with Python 3.13
on Linux.

```bash
cd python
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt -r requirements-figures.txt

# unit tests on small synthetic markets; no EMA data needed (289 passed, 25 skipped; about 12 minutes)
# (as in run_all.sh, env -u clears BESSBID_DATA_DIR, which would turn on the slower data tests, and BESSBID_WORK_DIR)
env -u BESSBID_DATA_DIR -u BESSBID_WORK_DIR python -m pytest -q

# November bids, validation and figures (about 4 minutes)
./run_all.sh --skip-tests --data-dir "/path/to/ema bidding comp" --work-dir /path/to/work
```

Use a work dir outside the repository: everything written there derives from EMA's
confidential data. The run ends with:

```
Done. Workbook: /path/to/work/submission.xlsx
      Plan: /path/to/work/submission.plan.csv; manifest: /path/to/work/submission.manifest.json; figures: /path/to/work/figures/
```

`requirements.txt` pins two tested sets of versions: one for Python 3.12 and newer, and one
for Python 3.10 and 3.11. With either set the workbook is byte-identical.
`requirements-figures.txt` adds matplotlib; it is needed only for the figures. Without it,
pass `--skip-figures`.

## Reproducing the submission

`./run_all.sh --data-dir D --work-dir W` runs the whole pipeline. Without `--skip-tests` it
first runs the unit tests. It writes:

| Output (in `W`) | Command | Reads | Runtime |
|---|---|---|---|
| `submission.xlsx`, the bid workbook for EMA | `python -m bessbid generate --data-dir D --work-dir W --out W/submission.xlsx --plan-out W/submission.plan.csv --config config/default.toml` | EMA's data folder `D` | about 3.2 min (about 340,000 LP solves) |
| `submission.plan.csv`, the per-period plan: energy MW, Regulation MW, SOC under every convention, forecasts | the same `generate` call | | |
| `submission.manifest.json`: inputs and their hashes, config, checks, information audit, run record | the same `generate` call | | |
| validation report (stdout) | `python -m bessbid validate W/submission.xlsx` | the workbook | < 5 s |
| `figures/fig01_stress_window.{pdf,svg,png}` (Nov 16-21) and `figures/figS01_november_plan.*` (the month), each with a `*_numbers.json` sidecar | `python plots/fig_november_plan.py W/submission.plan.csv W/figures` | the plan CSV | < 30 s |
| Aug-Oct walk-forward table (`docs/strategy.md`) | `python -m bessbid evaluate --data-dir D --work-dir W` | EMA's data | about 15 min |
| replication of all 5904 training clearing prices (`docs/market_model.md`) | `BESSBID_DATA_DIR=D python -m pytest tests/test_engine_data.py` | EMA's data | < 1 min |

Runtimes were measured on a Linux machine with 4 vCPUs (Intel Xeon, 2.1 GHz) and 15 GB of
memory. `generate` uses one core and about 0.7 GB of memory at peak. The first run on a new
work dir also builds parquet caches of the inputs, which adds about 40 s and raises the
peak to about 2 GB.

**Determinism.** Nothing is random: HiGHS runs single-threaded with a fixed seed, and the
workbook's created/modified times and zip entry dates are fixed. The same inputs therefore
give the same bytes. On EMA's Phase 1 data, with the pinned versions, the November workbook
has these fingerprints, which `generate` writes to the manifest:

| | SHA-256 |
|---|---|
| `submission.xlsx` | `66a433c352c4e1a2a3bce82d9813248450e63094fb369ca532aa57b694866803` |
| bid table (`table_sha256`, independent of the xlsx writer) | `54779305e5c07ba334ffc93f6e2d1faf40bbbc1df0c6cefe4d8ce71dfd3bd69f` |
| `submission.plan.csv` | `7daa3fcce58736b636081bf777e53d181763574cd18edde3b9b8c69943f037cd` |

These are the FAQ-aware default (`objective = "faq"`, `p_reg_two_sided = "maxmin"`,
`plan_margin_mwh = 0`) under EMA's timestamp notice of 4 Dec 2026 (`stack_pub_rule =
"ts_plus_28d"`). With `config/scenarios/faq_one_sided.toml` (`p_reg_two_sided = 0`, for an
EMA answer that Regulation is limited on the upward side only) the workbook is
`72fabb62d299a2317043944e8569a9093547e4a9b7265c511af21751aa9575c6` (table
`7544bee6...339d`, plan `dd45e169...f019`). Earlier defaults: the FAQ-aware plan with a
0.5 MWh margin (5-7 Dec) gave `1f4e24d5...5938`; the pre-FAQ workbook (`objective =
"legacy"`, `capacity_rule = "strict"`) was `d45c6e74...b0de`.

Running with `--config config/default.toml` or with no `--config` gives the same bytes.

**Checks in every run.** `generate` checks the workbook against every template rule with an
independent validator, reads it back and compares it with the bids, and checks that no input
was used before its legal time (`assert_no_leak`). It stops with exit code 1 if the November
pre-dispatch file is missing or incomplete. Details: [`docs/rules.md`](docs/rules.md).

**Command reference.**

```bash
python -m bessbid generate --data-dir D --work-dir W --out W/submission.xlsx \
    [--strategy full|regulation] [--plan-out FILE.csv] [--template FILE.xlsx] \
    [--month 2026-11] [--config FILE.toml] [--allow-incomplete-inputs]
python -m bessbid validate W/submission.xlsx [--month 2026-11] [--config FILE.toml] [--faq]
python -m bessbid inspect --data-dir D --work-dir W        # find and load the data, print a summary
python -m bessbid evaluate --data-dir D --work-dir W [--month 2026-08 ...] [--no-pf] [--config FILE.toml] \
    [--soc-policy none|clip|reject] [--engine config|old|faq|faq_2s|faq_both] [--soc-form F] [--soc-where W] [--soc-cut C]
python -m bessbid backtest --data-dir D --work-dir W (--bids X.xlsx | --strategy NAME) \
    [--month 2026-10 ...] [--mode maker|taker|both] [--convention sqrt|charge|discharge|all] \
    [--soc-policy none|clip|reject] [--tie strict|inclusive] [--config FILE.toml] \
    [--engine config|old|faq|faq_2s] [--soc-form strict|no_eta|net] [--soc-where in_lp|post] \
    [--soc-cut pro_rata|energy_first|as_first]
python -m bessbid.forecast --data-dir D --work-dir W --month 2026-11   # a month of forecasts
```

- `--strategy regulation` writes the fallback: 100 MW of Regulation at 0.01 in every period.
  It reads no market data.
- `--template` is required only if the data folder does not contain
  `BESS_Competition_Template.xlsx`.
- `--allow-incomplete-inputs` is for diagnostics only, not for a submission.
- `--engine faq` settles under EMA's FAQ rules of 4 Dec 2026 (signed capacity rows,
  SOC-limited scheduling, strict ties; use `--convention sqrt`, FAQ Q7); `evaluate --engine
  faq` reports both engines side by side. `validate --faq` adds the FAQ Q14 price bounds
  [0, 4500]. See [`docs/market_model.md`](docs/market_model.md), "EMA's FAQ engine".

Exit codes: 0 for success, 1 for a usage or input error, 2 if validation or the read-back
fails.

## Data

EMA's hackathon datasets are **confidential** (hackathon clause 21) and are **not included**.
Registered teams receive them from EMA; they are synthetic but may not be redistributed.
Put the folder anywhere outside the repository and pass it with `--data-dir`. The code finds
the files by name, at any depth.

- [`data/DATA_SOURCES.md`](data/DATA_SOURCES.md) lists each of the seven files: vintage,
  terms, the module that reads it, and its known quirks. The quirks include the +8 h
  timestamp shift in the 3-30 June rows of the Part 1 stacks (the cause of the period-33
  duplicates; EMA's notice of 4 Dec 2026 confirms the fix: period numbers are the
  reference), the publication column that EMA says to disregard (a stack row is published
  at its period + 28 days), the June stacks copied from July, and mixed timestamp formats.
- [`data/README.md`](data/README.md) explains where to put the data.

Caches, bids, plans, manifests and figures go to `--work-dir` and are never committed.
`.gitignore` blocks csv, parquet, xlsx and pickle files, `figures/`, `outputs/`, `work/`,
and everything in `data/` except its two README files.

## Repository structure

```
python/
├── README.md                  this file
├── run_all.sh                 tests -> generate -> validate -> figures
├── scripts/scenario_matrix.sh every scenario config -> workbook (+ walk-forward) and fingerprints
├── scripts/faq_engine_matrix.py strategies and probes under EMA's FAQ engine variants
├── requirements.txt           pinned runtime and test dependencies
├── requirements-figures.txt   pinned matplotlib (figures only)
├── pyproject.toml             package metadata (pip install .)
├── config/default.toml        every configuration key with its default value
├── config/scenarios/          one config per likely EMA answer, and the decision table
├── bessbid/                   the package (modules below)
├── plots/                     figure scripts and labstyle.py (lab figure style)
├── tests/                     pytest; data tests run only with BESSBID_DATA_DIR set
├── data/                      README and DATA_SOURCES.md only; the data stays outside the repo
└── docs/                      formulation, units, strategy, rules, market model, tests
```

| Module | Contents |
|---|---|
| `config.py` | `Config` (frozen dataclass), `load_config(path)` and `load_strategy_options(path)`. TOML/JSON overrides may be flat or grouped in tables; unknown keys are errors |
| `periods.py` | `month_slots(month)`, `period_start(date, k)`, `period_of(ts)`. All times are naive SGT |
| `io.py` | `find_files`, `find_template`, `load_clearing`, `load_predispatch(kind)`, `load_stacks`, `load_all`, `stack_report`, `copied_dates`, `file_sha256`. Parquet cache in `<work>/cache`, keyed by file name, size and mtime |
| `infoset.py` | `InfoSet` (time-gated, audited access to every input), `AuditEntry`, `LeakError` |
| `bids.py` | `Band`, `BidRow`, `PeriodBid`; builders `regulation_only`, `energy_fixed`, `energy_curve`, `make_period_bid(clip_as=...)`; `to_table` / `from_table` |
| `validate.py` | `validate_table(df, cfg, month)`, `validate_xlsx(path, cfg, month)`, `Violation`, `format_report` |
| `writer.py` | `write_submission(bids, template, out, cfg, month)` and `read_back(path)` |
| `strategy.py` | the `Strategy` protocol, `register_strategy`, `get_strategy(name, options=...)`, `check_complete` |
| `strategy_regulation.py` | `RegulationOnlyStrategy` (the fallback) |
| `strategy_full.py` | `FullParams` (`from_mapping`), `plan_month(month, infoset, cfg, params) -> (bids, plan frame, info)`, `plan_config`, `FullStrategy` (registered as `full`, the CLI default) |
| `engine.py` | EMA-replica clearing LP: `ClearingEngine`, `clear`, `clear_period`, `price_taker_clear`, `replicate`; `StackArrays`, `PeriodStack`, `BessOffer`, `ClearResult`; EMA's FAQ options: `faq_config`, `SocCaps`, `soc_caps`, `soc_cut` |
| `planner.py` | `ValueModel` (forecast stack cleared with our own offer), `make_action_grid`, `action_values`, `dp_backward` / `dp_forward` / `dp_plan`, `dp_backward_ramp` / `dp_forward_ramp`, `soften_end_values`; FAQ objective: `FaqReserveModel`, `allocate`, `StageValues`, `ladder_prices` |
| `soc.py` | SOC under every efficiency convention: `soc_paths`, `binding_soc`, `check_soc`, `y_bounds`, `y_terminal_min`, `SocIntervalTracker` (tested, not used by the shipped strategy); for the scenario configs `DeviationTracker` (extra bands around a planned path) and `regulation_cap` (Regulation sustainable from stored energy) |
| `calendar.py` | `learn_calendar(infoset, cut) -> EventCalendar` (outage cycles, contingency and surge windows learned from data) |
| `netdemand.py` | `NetDemandModel`: legal lead-2 h / 3 h net demand, day-ahead profile plus surge, error nodes |
| `stackmodel.py` | `StackModel`: offer-price factor model and the blend of the legal stacks (`forecast_stack(T, decision_time, outage)`) |
| `forecast.py` | `Forecaster(data, cfg).fit(cut)`: `.lead2`, `.lead2_many`, `.day_ahead`, `.scenarios`, `.backcast()`; `walk_forward`, `evaluate`, `month_forecasts` |
| `eventbias.py` | `event_keys`, `backcast_residuals`, `fit_event_bias -> EventBias`: the optional event-window bias correction of the planning energy price (`event_bias`) |
| `_clearlp.py` | small reference clearing LP, cross-checked against `engine.py` in the tests |
| `checks.py` | `calendar_consistency(fc, Ts)`: the learned event calendar against each period's legal pre-dispatch vintage (reported only) |
| `backtest.py` | `simulate(bids, month, data, mode, convention, soc_policy, ...)`, `run_months`, `MarketData`, `soc_path` |
| `evaluate.py` | `evaluate(ds, cfg, months, params, soc_policy=..., engine_cfg=...)`: walk-forward pseudo-Novembers, against Regulation-only and `perfect_foresight_plan`, optionally also under the FAQ engine; `compare_engines` (fixed bid tables under several engine variants); `single_miss_exposure` (SOC breaches if one energy band fails to clear) |
| `runinfo.py` | `run_info`: git commit and dirty flag, Python, package and HiGHS versions, platform, runtime (the manifest's `run_info`) |
| `cli.py` | `python -m bessbid generate \| validate \| inspect \| backtest \| evaluate` |

**Adding a strategy.** A strategy is any object with a `name`, a `needs_data` flag and
`generate(month, infoset, cfg) -> list[PeriodBid]` that returns one bid per period. Register
it with `bessbid.strategy.register_strategy("name", "module:Factory")`. A strategy should
read data only from the `InfoSet` and build bids only with the `bids.py` builders, which
enforce rounding and the capacity rule. `write_submission` refuses tables that fail
`validate_table`.

## Model notes

- **Formulation.** [`docs/formulation.md`](docs/formulation.md) states the clearing LP
  (Eq. (1)-(11)) and the planner (Eq. (12)-(23)): the SOC dynamic programme, the value
  model with price impact, the capacity rule, the SOC limits under three conventions with
  margin, the ramp limit, the event charging ban (and its optional overnight exception) and
  the terminal SOC, and the optional event-window bias correction (13b). The matching code
  lines in `engine.py`, `planner.py`, `soc.py`, `strategy_full.py` and `bids.py` carry
  `# Eq. (n)` comments. Units and signs are in [`docs/units.md`](docs/units.md).
- **Strategy, results and open questions.** [`docs/strategy.md`](docs/strategy.md) covers
  the strategy, the walk-forward results, the investigations, what to expect for November,
  and the assumptions to confirm with EMA.
- **Rules.** [`docs/rules.md`](docs/rules.md) covers the capacity rule, the offer rules, the
  information rules, the data fixes, and what `generate` does step by step.
- **Market engine, backtest and forecasts.** See
  [`docs/market_model.md`](docs/market_model.md).
- **Tests.** [`docs/testing.md`](docs/testing.md) describes what each test file checks.
- **Software.** Python >= 3.10, tested with 3.13 (numpy 2.5.3, pandas 3.0.5) and 3.11
  (numpy 2.2.6, pandas 2.2.3). The LP solver is HiGHS 1.16.0 through `highspy` 1.16.0. It
  is open source and the only solver used, so there is no commercial-solver configuration
  and no reduced configuration: the full November run takes about 4 minutes on one core.
  The exact versions of each run are in the manifest's `run_info`.
- **Configuration.** [`config/default.toml`](config/default.toml) lists every key with its
  default value and a comment. A file passed with `--config` needs only the keys it
  changes. `[strategy.full]` sets the strategy parameters (`FullParams`) and
  `[strategy.regulation]` sets the fallback's. The main options:

  | Key | Default | Meaning |
  |---|---|---|
  | `capacity_rule` | `"faq"` | EMA's FAQ Q11/Q12: in each offered energy direction, signed energy MW + all AS MW <= 100, and <= 100 MW of energy each way (`"strict"`: sum of \|energy MW\| + all AS MW <= 100, the pre-FAQ rule; `"max_side"`, `"physical"`) |
  | `offer_price_min`, `offer_price_max` | 0, 4500 | offer price bounds (FAQ Q14) |
  | `[strategy.full] objective` | `"faq"` | `"faq"`: the stage values include the reserves EMA's FAQ engine schedules at each start-of-period SOC (Eq. (31)-(35)); `"legacy"`: the pre-FAQ objective |
  | `[strategy.full] p_reg_two_sided` | `"maxmin"` | weight in [0, 1] of the two-sided Regulation reading, or `"maxmin"` (offer only what both readings schedule); 0 if EMA confirms the one-sided reading |
  | `[strategy.full] faq_offer`, `faq_stack`, `plan_margin_mwh`, `soc_conventions` | `"one_sided"`, `"contingency"`, 0.0, `"auto"` | offered reserves (`"two_sided"`, `"union"`), the reserve stacked on Regulation, the SOC margin of the FAQ plan (MWh), the SOC conventions of the plan (sqrt only for `"faq"`). `faq_offer` is ignored when `p_reg_two_sided = "maxmin"`, which always offers `"two_sided"`; the manifest records the effective mode as `plan.info.faq.offer` |
  | `[strategy.full] no_charge_in_events` | not set | ban charging in event windows; not set = true for `"legacy"`, false for `"faq"` |
  | `soc_margin_mwh` | 2.0 | SOC margin inside 5-95 MWh kept by the legacy planner (the FAQ plan uses `plan_margin_mwh` = 0) |
  | `terminal_soc_frac` | 0.5 | minimum SOC at the end of the month, under every convention |
  | `bess_ramp_mw` | 42.0 | largest change of the energy schedule per period (0 = no limit) |
  | `gate_closure_min` | 65 | information cut: data for period T must be available by T - 65 min |
  | `engine_capacity`, `engine_soc` | `"physical"`, `"none"` | evaluation engine only: `"faq_signed"` = discharge − charge + P + C + R <= 100, one direction (FAQ Q11/Q12); `"faq"` = scheduled MW limited by the SOC at the period start (FAQ Q8/Q9) |
  | `engine_soc_form`, `engine_soc_where`, `engine_soc_cut`, `engine_tie`, `engine_reg_down` | `"strict"`, `"in_lp"`, `"pro_rata"`, `"lp"`, `false` | the FAQ engine's variants: cap form `strict` / `no_eta` / `net`, caps in the LP or cut afterwards (`post`, cut order), strict ties (FAQ Q16), two-sided Regulation (reading `faq_2s`, Eq. (27d)) |
  | `stack_pub_rule` | `"ts_plus_28d"` | an offer-stack row is published at its corrected period time + 28 days (EMA's notice of 4 Dec 2026), so it is usable for T iff ts + 28 d <= T - 65 min; `"column"` (the file's `assumed_publication_time_sgt`, 8 h later) is the pre-notice conservative reading |
  | `[strategy.full] charge_cap_mw`, `discharge_cap_mw`, `event_discharge_cap_mw` | 50, 50, 100 | size caps of the energy actions (MW) |
  | `[strategy.full] guard_margin_mw`, `guard_price` | 300, 400 | charging bans and the lead-2 h charge guard |
  | `[strategy.full] refine` | `"guard"` | `"none"`, `"guard"` or `"lead2"` (gate-time re-optimisation) |
  | `[strategy.full] event_recharge` | `"none"` | `"overnight"`: allow charging in cheap night periods of the 19-day event windows (`"overnight_all"`: every event window); tested, not adopted (about 0 over Aug-Oct, loses in Sep and Oct; [`docs/strategy.md`](docs/strategy.md)) |
  | `[strategy.full] event_recharge_hours`, `event_recharge_max_price`, `event_recharge_hurdle` | [0, 7], 350, 0 | night hours, forecast price cap and extra planning cost (S$/MWh) of that exception |
  | `[strategy.full] event_bias` | `"none"` | `"residual"`: correct the planning energy price inside event windows by the mean residual of the same event bucket (cycle, event day, surge flag, 3-h block), learned at the fit cut from backcasts of past event days. Cuts the Aug-Oct event-window forecast MAE from 44 to 31 S$/MWh (surge nights: bias +68 -> +18), but the plan's value does not change (+0.2k maker, -0.3k taker per 30 days, losing in Aug and Oct), so it is not adopted ([`docs/strategy.md`](docs/strategy.md)) |
  | `[strategy.full] event_bias_hours`, `event_bias_clip`, `event_bias_shrink` | 3, 500, 0 | hour block of the buckets, residual clip (S$/MWh) and shrinkage (periods) of that correction |

## If EMA answers our questions differently

The one answer that still changes the FAQ-aware default is whether Regulation is also
limited by the headroom below 95 %: if EMA says it is not, run
`config/scenarios/faq_one_sided.toml`; if it says it is, keep the default. The other files
in `config/scenarios/` predate the FAQ: they use the legacy objective, and most of the
questions they answer are settled by the FAQ (see the status table in their README).
[`config/scenarios/README.md`](config/scenarios/README.md) is a decision table: for each
likely answer from EMA (capacity reading, SOC breaches, efficiency split, pre-dispatch
reading, ramp limit, Regulation SOC rules, offer price limits) it names a ready config in
`config/scenarios/`, its Aug-Oct gain against the default under the same assumption, its
risk and its November workbook fingerprint. Switching means passing that file to
`run_all.sh --config`. `scripts/scenario_matrix.sh` regenerates every scenario's workbook
(and, with `--evaluate`, its walk-forward). The options behind them (`pr_bands`,
`reserve_fill`, `regulation_soc_rule`, the `physical` capacity reading, `evaluate
--soc-policy`) all default to the submitted behaviour, so the default workbook is unchanged.

## Citation

Cite the archived code using [`CITATION.cff`](CITATION.cff). The Zenodo record (metadata in
[`.zenodo.json`](.zenodo.json)) stays embargoed until 12 December 2026, after the submission
deadline; its DOI will be added here once the record is published.

## Licence

The code is released under the [MIT licence](LICENSE), copyright (c) 2026 Kaarthi A
Gnapathy. EMA's data is not covered by this licence: it stays under the hackathon's
confidentiality terms (clause 21) and is not included.

## Contact

Kaarthi A Gnapathy, University of California San Diego.
