# Scenario configs: what to run when EMA answers

## After EMA's FAQ (status on 7 Dec 2026)

The default (`config/default.toml`) is the FAQ-aware max-min plan (`objective = "faq"`,
`p_reg_two_sided = "maxmin"`, `plan_margin_mwh = 0`; workbook
`66a433c352c4e1a2a3bce82d9813248450e63094fb369ca532aa57b694866803`). At the planned
efficiency √0.85 it is not cut under either reading of the one question the FAQ leaves open
(a slightly lower engine efficiency causes small cuts, −1.1k to −6.9k per 30 days; see
[`../../docs/strategy.md`](../../docs/strategy.md), "Caveats"), so only one answer still
calls for a different config:

| If EMA says | Use config | Aug-Oct, maker, per 30 d, under that answer | November forecast market | Workbook SHA-256 |
|---|---|---|---|---|
| Regulation is limited by the SOC on the upward side only (FAQ Q8 as written) | `faq_one_sided.toml` (`p_reg_two_sided = 0`) | 1,562.5k against 1,423.1k for the default (+139.4k); 796.0k (−627.1k) if the two-sided reading holds after all | 1,285.6k against 1,146.3k | `72fabb62d299a2317043944e8569a9093547e4a9b7265c511af21751aa9575c6` |
| Regulation also needs headroom below 95 % (RC390 D.19A.4) | keep `default.toml` | 1,423.1k (best of every plan tested) | 1,146.3k | as above |
| No answer before the freeze | keep `default.toml` | best in expectation if P(two-sided) > 0.22; smallest maximum regret | | |
| No BESS ramp limit (FAQ silent) | keep `default.toml` (a copy with `[market] bess_ramp_mw = 0` gains +3.4k, not worth a late change) | | +3.9k | |

The evidence is in [`../../docs/strategy.md`](../../docs/strategy.md), "Decision
evaluation". Status of the pre-FAQ scenarios below:

| # | Question | Status after the FAQ |
|---|---|---|
| S1, S2 | SOC breaches: clip, reject or penalise? | answered (Q8/Q9: the engine limits the scheduled MW, no penalty); obsolete |
| S3, S3' | capacity reading | answered (Q11/Q12: signed sum of scheduled quantities; the default uses `capacity_rule = "faq"`); obsolete |
| S4 | efficiency split | answered (Q7: √0.85 each way; the FAQ plan uses it); obsolete |
| S5 | broad pre-dispatch reading | not answered; Q17 restates the 65-minute gate, which the default meets under the strict reading; no change |
| S6 | ramp limit | not answered; see the table above |
| S7 | Regulation sustainable from stored energy | superseded by the FAQ's SOC rule (Q8/Q9) and its two-sided reading, which the default covers |
| S8 | ties at the clearing price | answered (Q16: strict); the default's bands are never marginal; obsolete |
| S9, S9' | offer price limits | answered (Q14: [0, 4500]); the default complies; obsolete |

The files below are kept so that their numbers stay reproducible; each sets
`objective = "legacy"` and would also need re-running under the FAQ objective before use.

## Pre-FAQ scenarios (legacy objective)

We sent EMA nine questions (capacity rule, SOC breaches, price-maker re-clearing,
pre-dispatch reading, ties at the clearing price, ramp limit, blank rows, November process,
IP). The submitted workbook assumes the cautious answer to each. This folder holds a ready
config for each likely answer, so that when EMA replies the team only switches the config
and reruns:

```bash
cd python
./run_all.sh --data-dir "/path/to/ema bidding comp" --work-dir /path/to/work \
    --config config/scenarios/<name>.toml
```

**These are pre-FAQ scenarios.** Since EMA's FAQ of 4 Dec 2026 the default strategy uses
the FAQ objective (`objective = "faq"`, the FAQ offered-MW rule `capacity_rule = "faq"`;
[`../../docs/strategy.md`](../../docs/strategy.md), "FAQ-aware strategy"). Every file here
therefore also sets `objective = "legacy"` and (except S3, which sets `physical`)
`capacity_rule = "strict"`, so it reproduces the workbook and the numbers below. In the S4
files `y_step` is now 1.0 grid-side MWh (the planning coordinate is Y = s0 + N), which gives
the same 2 MW / 1.7 MW action grid as before.

A scenario file holds only the keys it changes; everything else keeps the default of
`config/default.toml`. Keys of different files do not overlap except where noted, so two
answers can be combined by copying both files' keys into one file (see "Combining answers").
`scripts/scenario_matrix.sh` regenerates every scenario's November workbook (and, with
`--evaluate`, its walk-forward) into a work dir. The pre-FAQ default config gave the workbook
`d45c6e743990b47dd44ae1a171946be0c815f7105218f2b2a1518ff45ff0b0de` under EMA's stack
publication rule of 4 Dec 2026 (`stack_pub_rule = "ts_plus_28d"`; under the earlier
`"column"` reading it was `c6260df22a9262adfc8bc3ea4743f2502b21d0c93e0e070e35d1cc3d831ed1a5`).
The gains, compliance figures and baseline numbers below were measured under that earlier
reading and have not been re-run; the fingerprints were regenerated under the new rule.

**EMA's FAQ of 4 Dec 2026 answers several of these questions** (capacity: the signed sum
of scheduled Energy and reserves, Q11/Q12; SOC: the engine limits the scheduled MW by the
available SOC instead of penalising, Q8/Q9; efficiency: sqrt split, Q7; prices: [0, 4500],
Q14; ties: a band at exactly the price does not clear, Q16). Under a replica of those rules
(`--engine faq`) S3, S4 and S2 lose as much as the default (Aug-Oct, maker, per 30 days:
934.5k, 889.9k and 1,034.0k against 926.0k for the default and 1,230.1k for Regulation
only), and S7 keeps 1,215.5k; a plan that keeps the SOC at or above 60 MWh makes 1,527.5k.
See `docs/market_model.md` ("EMA's FAQ engine") and `docs/strategy.md`. The table below
predates the FAQ.

**How the numbers were made.** Each config was run through the Aug-Oct walk-forward exactly
like the default (`python -m bessbid evaluate --no-pf --config <file>`, with
`--soc-policy clip|reject` where the scenario says EMA clips or rejects). Gains are per 30
days, as a price maker / price taker, against **the default config judged under the same
assumption** (the default's own uplift over Regulation-only is +114,581 maker / +129,804
taker; Regulation-only earns 1,480,804 / 1,625,458). SOC ranges are in MWh under the
convention named. "Single miss" counts, for every energy band of the Aug-Oct plans, whether
the SOC would leave 5-95 % if that one band failed to clear and all others cleared (under
the all-loss-on-discharge convention unless stated). Ramp, Regulation sustainability (S7)
and the capacity rows (S3) were checked period by period on the walk-forward's plan files
(`evaluation_plan_<month>.csv`); offer price limits (S9) with
`python -m bessbid validate <workbook> --config <file>` on the November workbooks.

### Decision table

| # | If EMA says | Use config | Gain vs default, per 30 d (maker / taker) | Compliance under that answer (Aug-Oct) | Risk |
|---|---|---|---|---|---|
| S1 | SOC is enforced by clipping or rejecting dispatch, no penalty | **keep `default.toml`** (`s1_pr_bands_events.toml` exists but loses) | 0 / 0 for the default; the price-responsive variant -39.8k / -41.3k (clip), -48.1k / -45.0k (reject) | default: 0 clipped, 0 rejected, SOC 7.0-93.0 | none for the default; extra bands displace Regulation and drain SOC the plan needs later |
| S2a | SOC breaches are penalised (cost per MWh or per period) | `s2_caps30.toml` | caps30 -2.2k / -8.1k (for reference: margin6 -9.3k / -11.2k, margin12 and margin25 cost more; all three are dominated by caps30 or S2b) | 0 breaches; worst single miss 15 MWh (caps30) or 35 MWh (margin6) outside the limits | breaches only if a band fails to clear, which never happened in any backtest |
| S2b | Any SOC breach disqualifies the submission | `s2_robust_c20_m12.toml` | -27.4k / -38.1k | 0 breaches, and **0 single-miss breaches** (1130 cases) | gives up a quarter of the energy uplift to make every single miss safe; the guarantee covers one missed band only (with two misses, 41% of pairs breach in November, by at most 10 MWh) |
| S3 | Capacity rule is the physical reading: discharge + AS <= 100 and charge + Regulation <= 100 | **switch to `s3_physical_contingency.toml`** | +21.3k / +21.6k (`_planned` variant +21.4k / +21.8k) | physical rows at most 100 MW in every period; Contingency (29.4 MW on average) in all 460 charging periods; SOC 7.0-93.0, 0 breaches (activation 0) | under the strict reading those 460 periods sum to 100-150 MW, so switch only on a clear "physical" answer; the `_planned` variant adds about 0.1k for a different plan, not worth it |
| S3' | Capacity is `max_side` (max(charge, discharge) + all AS <= 100) | **keep `default.toml`** | 0 / 0 | same bids | the planned schedule never charges and discharges in one period, so `max_side` adds nothing; price-responsive pairs that it would allow lose (S1) |
| S4a | Loss is all on discharge (eta_c = 1, eta_d = 0.85) | `s4_eff_discharge.toml` | 0 / 0 (same bids as the default) | SOC 7.0-93.0, 0 breaches | none; it is the default's binding convention |
| S4b | Loss is split evenly (sqrt) | `s4_eff_sqrt.toml` | +6.6k / +8.2k | SOC 7.6-92.4 under sqrt, 0 breaches | under either other convention the plan breaches in about 70% of periods (3135-3222 of 4416 Aug-Oct; about 1000 of 1440 in November), reaching 0 and 100 MWh; switch only if EMA states exactly how its simulator splits the 85% |
| S4c | Loss is all on charge (eta_c = 0.85, eta_d = 1) | `s4_eff_charge.toml` | +14.9k / +18.3k | SOC 7.5-92.5 under that convention, 0 breaches | as S4b |
| S5 | Broad pre-dispatch reading allowed | **keep `default.toml`** (`s5_broad_predispatch.toml` exists) | +0.1k / -2.2k | default (strict reading) is valid under the broad reading too; SOC 7.0-93.0, 0 breaches either way | none: the extra rows add no forecast skill |
| S6a | No BESS ramp limit | **keep `default.toml`** (`s6_no_ramp.toml` exists) | -0.1k / +0.0k | default ramps at most 42 MW, valid with no limit; SOC 7.0-93.0, 0 breaches | none; without the limit steps reach 98.6 MW and the worst single miss grows from 41 to 56 MWh |
| S6b | Ramp limit 20 MW per period | **switch to `s6_ramp20.toml`** | +0.1k / -2.5k | default: 477 of 4416 periods step more than 20 MW (143 of 1440 in November); `s6_ramp20`: max step 20 MW, 0 over; SOC 7.0-93.0, 0 breaches | none; costs at most 2.5k as a taker. For a different rate, set `[market] bess_ramp_mw` to it |
| S7 | Regulation must be sustainable from stored energy for 30 min each way (RC386-style) | **switch to `s7_regulation_sustain_planned.toml`** | +81.6k / +89.8k over the 76.5 MW Regulation-only fallback (1,134,577 / 1,243,475); +814.8k / +908.0k against the default with its Regulation cut to what it sustains (`s7_regulation_sustain_posthoc.toml`, 401k / 425k per 30 d); -379.2k / -421.9k against today's unconstrained default | default as submitted: Regulation not sustainable in 4253 of 4416 periods (by up to 96.6 MW); `_planned`: 0 periods, SOC 7.0-65.0, 0 breaches; single miss 3 of 239 cases, at most 9 MWh (November workbook: 10 of 84, at most 15 MWh) | the rule itself costs about a quarter of revenue; the plan keeps SOC low-to-mid so that up- and down-Regulation both stay sustainable. Never use the `_posthoc` variant (-733k / -818k against its own fallback) |
| S8 | A band priced exactly at the clearing price does not clear, or clears partially | **keep `default.toml`** | 0 / 0 | every fixed band is far from any clearing price (see "Notes") | none |
| S9 | Offer prices limited to [-1000, 1000] (or to the training maximum) | **switch to `s9_offer_cap1000.toml`** (`s9_offer_cap2058.toml` for the training-max cap) | 0 / 0 (same Aug-Oct revenue: no charging period met an energy price above the cap) | default: 157 charge bands at 3000 in the November workbook break either cap; each `s9_*` workbook validates clean against its cap; SOC 7.0-93.0, 0 breaches | a charge band priced at 1000 fails to clear if the energy price exceeds 1000 (32 of 5904 training periods), which would shift the SOC like a single miss; none at 2058 |
| S9' | Negative offer prices allowed | **keep `default.toml`** | 0 / 0 | - | none: the lowest training energy price is 133.76 |

### November workbook fingerprints

SHA-256 of the November workbook each config gives under EMA's stack publication rule of
4 Dec 2026 (`scripts/scenario_matrix.sh` with the same data folder; every one passes `bessbid validate` against its own config). Only configs
whose workbook differs from the default are listed; `s4_eff_discharge.toml` gives the
default's workbook.

| Config | Workbook SHA-256 |
|---|---|
| pre-FAQ `default.toml` (legacy objective, strict capacity rule; no longer the default) | `d45c6e743990b47dd44ae1a171946be0c815f7105218f2b2a1518ff45ff0b0de` |
| `s1_pr_bands_events` | `7f32b66ad32308b201d1bbb4422e20e15eb25ddf5c604731b21ddc19795622b1` |
| `s2_caps30` | `9f94eb71889c5d68b947d55d3456240e0377601bbc02d96af9ea2ad1494adfd6` |
| `s2_margin6` | `75cf8764392ae706fb9dc264740ef5cd22e5f254c7bbf716106fa54256bc156d` |
| `s2_margin12` | `caf7fca0b7121a29a1f07a37c41dd3b8c6d0ef42c264f614478ea4663f8d112e` |
| `s2_margin25` | `1209682e1c7fb9e36b127e8ff8216441170dab6ec609cc915e81e04fecb5e110` |
| `s2_robust_c20_m12` | `97b43e4ee4eabf76f436a8cde517016523c873f613220a10f74454590384ef67` |
| `s3_physical_contingency` | `71895f2a182e4640b99a7e5588ff6880a3d4ce43a04f38f0ebd488f11abd051b` |
| `s3_physical_contingency_planned` | `1608a2c7a186a26140e01011b9bd21e85eca6d466ae16b213cfdcf2f9000b34e` |
| `s4_eff_sqrt` | `f2f0fa3b27e5fbfaf0e397d831d807a86ba478048ceb6f437ebcaf2fcee70db8` |
| `s4_eff_charge` | `78b36a25cf88ec82416237229fd6a2f37a1c7eb32d639085cef5f02c9e26ed3b` |
| `s5_broad_predispatch` | `33e1e460f1b8f05b589e37a8f37196ed697e2def9dadf65e809c3000d77da478` |
| `s6_no_ramp` | `fe2c91871f5ae43e46fe054b3f3ca02e0c56077051211da201f276fc030f2815` |
| `s6_ramp20` | `d7e7b3e0e9aee52972617bca8c6c35f6ac45160c40e332c0eee43157ffb83120` |
| `s7_regulation_sustain_planned` | `2bb18f821299c85be973f5528005f9de7b8b09c468986fb0deed7a79a0eebb49` |
| `s7_regulation_sustain_posthoc` | `0a300d5e6924b7b4722bee0bcde3b0a2edd466253c48d2a4889563c131eae15e` |
| `s9_offer_cap1000` | `2715285bb575d2e824010dad41c6c546afc7ff983fad2d615faba0b8319e1fcd` |
| `s9_offer_cap2058` | `d114583e3e8bd0e0d8fd3143c3429e62bb83ee745b7d603add293c75e544b114` |

### Notes

- **S8, ties at the clearing price.** The planned energy bands are offered at 0.01
  (discharge) and 3000 (charge, or the S9 cap), Regulation at 0.01, Contingency (S3) at the
  AS floor. The lowest training energy price is 133.76 and the highest about 2058, so no
  fixed band sits at a clearing price; partial clearing could only affect a band that is
  marginal, and none is.
- **SOC exit code.** `evaluate` exits with status 2 for `s4_eff_sqrt` and `s4_eff_charge`
  because their plans breach under the two conventions they no longer plan for; that is by
  design (rows S4b, S4c).
- **S7 Regulation-only fallback.** Both S7 files also set `[strategy.regulation] mw = 76.5`,
  the Regulation that 50 % SOC sustains, so `--strategy regulation` stays valid under that
  answer.

### Combining answers

EMA will answer several questions at once. Put the keys of every config that applies into
one new file in this folder (for example `combo_s3_s6b.toml`), so that
`tests/test_contingency.py` checks it and `scripts/scenario_matrix.sh` builds it. Which
keys each file sets:

| Answer | Keys |
|---|---|
| S2 | `[bess] soc_margin_mwh`; `[strategy.full] charge_cap_mw`, `discharge_cap_mw`, `event_discharge_cap_mw` |
| S3 | `[rules] capacity_rule`; `[strategy.full] reserve_fill` (and `reserve_value`) |
| S4b, S4c | `[bess] efficiency_conventions`, `soc_margin_mwh`; `[strategy.full] y_step` |
| S5 | `[information] strict_predispatch` |
| S6 | `[market] bess_ramp_mw` |
| S7 | `[strategy.full] regulation_soc_rule`, `regulation_sustain_h`; `[strategy.regulation] mw` |
| S9 | `[offers] charge_cap_price`, `offer_price_min`, `offer_price_max` |

The only overlap is `soc_margin_mwh` between S2 and S4b/S4c. The 50 MWh start must lie on
the SOC planning grid, i.e. (45 - margin) / `y_step` must be a whole number, or `generate`
stops with "initial SOC must lie on the planning grid". Usable margins:

- S4c (`y_step = 0.85`): 2.5, 5.9, 11.85, 12.7 MWh. With S2b take 12.7: a missed 20 MW
  discharge then leaves 10 MWh more SOC, a missed 20 MW charge 8.5 MWh less.
- S4b (`y_step = 0.9219544457292888`): 2.5900954964527187, 6.277913279369869,
  11.809639953745602, 12.731594399474893 MWh.
- Default grid (`y_step = 0.5`): any multiple of 0.5.

The S2 files overlap one another (take one). S7 enforces sustainability under all three efficiency conventions; if EMA also confirms one convention (S4), set `efficiency_conventions` to that one in the S7 file too, since the fallback Regulation MW could then rise (for example to 90 MW under eta_c = 0.85, eta_d = 1). S3 + S7 and S4 + S7 are the combinations most worth walking forward first. Combinations have not been walked forward;
before submitting one, run `python -m bessbid evaluate --no-pf --config <file>` and check
it against the rows above.
