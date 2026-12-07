# Formulation

This note states the two optimisation models in `bessbid`:

1. the **clearing LP** (`bessbid/engine.py`), a replica of EMA's per-period market clearing
   that the backtest and the planner's price forecasts use; and
2. the **bid planner** (`bessbid/planner.py`, `bessbid/soc.py`, `bessbid/strategy_full.py`), a
   dynamic programme over the battery's state of charge that sets the November energy
   schedule and, under EMA's FAQ rules, the reserves offered with it (Eq. (31)–(35)).

Equation numbers match the `# Eq. (n)` comments in the code. Units are in
[`units.md`](units.md): MW for power, MWh for energy and SOC, S$/MWh for prices, and a trading
period of h = 0.5 h.

---

## 1. Clearing LP (`engine.py`)

One linear programme per 30-minute trading period t. It was reverse-engineered from the
training data and reproduces all 5904 training periods (Jul 1 – Oct 31) to within
0.002 S$/MWh for all four prices.

### Sets and indices

| Symbol | Meaning |
|---|---|
| f ∈ F | generating facilities in the offer stack (32 in EMA's data) |
| b ∈ B | energy bands of a facility (5 in EMA's data, ascending in price) |
| k ∈ {P, C, R} | reserve products: Primary, Contingency, Regulation |
| j ∈ J_D, J_G, J_k | BESS bands: discharge (MW > 0), charge (MW < 0), reserve k |

### Parameters

| Symbol | Meaning | Source |
|---|---|---|
| Q_fb, p^E_fb | energy band MW and offer price | offer stack (`offered_mw`, price) |
| Q^k_f, p^k_f | reserve offer MW and price of product k | offer stack |
| A_f(t) | available MW of facility f | offer stack (`available_mw`) |
| D_t | net demand (MW) | `net_demand_mw` (training) or forecast |
| Req_k(t) | reserve requirement (MW) | clearing file or learned calendar |
| σ_P, σ_C, σ_R | shortfall prices 750, 1000, 1200 S$/MWh | `Config.shortfall_price_*` |
| VoLL | value of lost load, 4500 S$/MWh (assumption; never reached) | `Config.voll` |
| ρ_g | generator ramp-up fraction, 0.42 per period | `Config.ramp_up_frac` |
| e_f(t−1) | facility energy dispatch of the previous period (ramp state) | previous solve |
| q_j, o_j | BESS band MW and offer price | our bid |
| P_max | BESS rating, 100 MW | `Config.power_mw` |

### Variables (all ≥ 0)

e_fb (energy per facility band), p_f, c_f, r_f (reserves per facility), s_P, s_C, s_R
(reserve shortfalls, uncapped), u (unserved energy), d_j and g_j (BESS discharge and charge
per band), β_kj (BESS reserve per band).

### Objective: minimise offer cost

    min  Σ_fb p^E_fb e_fb + Σ_f (p^P_f p_f + p^C_f c_f + p^R_f r_f)
         + σ_P s_P + σ_C s_C + σ_R s_R + VoLL u
         + Σ_j o_j d_j − Σ_j o_j g_j + Σ_kj o_kj β_kj                                  (1)

A charge band enters with a negative cost: it is a demand bid that clears when the price is
above its offer.

### Constraints

Energy balance (dual λ_E):

    Σ_fb e_fb + u + Σ_j d_j − Σ_j g_j = D_t                                              (2)

Reserve requirement for each k (dual λ_k):

    Σ_f k_f + s_k + Σ_j β_kj ≥ Req_k(t)                                                  (3)

Joint headroom of each facility:

    Σ_b e_fb + p_f + c_f + r_f ≤ A_f(t)                                                  (4)

Generator ramp-up, when a ramp state is given (backtests chain it from a cold start on
Jul 1; forecasts are cold-started):

    Σ_b e_fb ≤ e_f(t−1) + ρ_g A_f(t)                                                     (5)

Equation (5) is applied by clipping each facility's band capacities in merit order
(`_ramp_clip`). Bands are ascending in price, so this gives the same LP as an explicit row.

Offer bounds:

    0 ≤ e_fb ≤ Q_fb,   0 ≤ k_f ≤ Q^k_f,   s_k, u ≥ 0 (uncapped)                          (6)

BESS physical joint rows (discharge side and charge side):

    Σ_j d_j + Σ_kj β_kj ≤ P_max                                                          (7)
    Σ_j g_j + Σ_j β_Rj ≤ P_max                                                           (8)
    0 ≤ d_j, g_j, β_kj ≤ q_j                                                             (9)

The bid builders enforce the stricter offered-MW rule (12) on every bid, so rows (7)–(8)
never bind for our own bids.

### Prices

Clearing prices are the duals of the balance and requirement rows:

    π_E(t) = λ_E of (2),   π_k(t) = λ_k of (3) for k ∈ {P, C, R}                         (10)

### Price-taker awards

When prices are fixed (the price-taker evaluation), `price_taker_clear` awards each band that
is in the money:

    discharge band j:  o_j < π_E;   charge band j:  o_j > π_E;   reserve band:  o_kj < π_k   (11)

With the default `tie='strict'` (RC383 wording), a band offered exactly at the price does not
clear. If rows (7)–(8) would be exceeded, MW go to the largest margins first.

### EMA's FAQ rules (evaluation options, Eq. (7f)–(8f) and (24)–(30))

EMA's FAQ of 4 Dec 2026 says how its evaluation engine treats the BESS. These rules are
config options of the engine and the backtest (`Config.engine_*`, `backtest`/`evaluate
--engine faq`); the defaults are the pre-FAQ engine above, so every earlier number
reproduces. `engine.faq_config(cfg)` selects the reference variant (signed rows, strict SOC
cap in the LP, strict ties). Notation: d = Σ_j d_j, g = Σ_j g_j, β_k = Σ_j β_kj, h = 0.5 h,
S_t the SOC (MWh) at the **start** of period t, S_min = 5, S_max = 95, and η_c = η_d = √0.85
≈ 0.922 (FAQ Q7, the sqrt convention).

**Signed capacity rows** (`engine_capacity = "faq_signed"`, FAQ Q11/Q12) replace (7)–(8):

    d − g + β_P + β_C + β_R ≤ P_max                                                     (7f)
    d ≤ P_max,   g ≤ P_max,   and d · g = 0 (one direction only)                          (8f)

A charge offsets upward MW: charging 60 MW allows up to 160 MW of reserves, discharging
60 MW up to 40 MW (FAQ Q12's examples); −100 MW of Energy with 200 MW of reserves is
allowed (Q11). The complementarity d · g = 0 is not linear: if the LP clears both
directions, the period is re-cleared once with every charge band at 0 MW and once with
every discharge band at 0 MW, and the solution with the lower objective (1) is kept.

**SOC-limited capacity** (`engine_soc = "faq"`, FAQ Q8/Q9). Reserves and Regulation are
never activated (0 MWh), but the scheduled MW must be deliverable from the stored energy
above S_min for the whole period. The FAQ leaves the exact form open, so three forms of the
upward row are selectable (`engine_soc_form`):

    strict:  d + β_P + β_C + β_R ≤ U_t = (S_t − S_min) · η_d / h                           (24)
    no_eta:  d + β_P + β_C + β_R ≤ (S_t − S_min) / h                                       (25)
    net:     max(0, d − g + β_P + β_C + β_R) ≤ (S_t − S_min) · η_d / h                     (26)

`no_eta` is FAQ Q8's example read literally (10 % SOC = 5 MWh usable = 10 MW "before
accounting for discharge efficiency"); `strict` applies η_d (9.22 MW); `net` lets a charge
offset upward MW as in (7f), since reducing a charge needs no stored energy (Q11). As
U_t ≥ 0, (26) is the linear row d − g + Σβ ≤ U_t. In every form the energy itself keeps the
SOC inside the limits:

    d ≤ (S_t − S_min) · η_d / h,     g ≤ (S_max − S_t) / (η_c · h)                         (27)

At S_t = 50 MWh, U_t = 45 × 0.922 / 0.5 = 83.0 MW, so 100 MW of Regulation alone is cut to
83.0 MW; the full 100 MW needs S_t ≥ S_min + 100 h / η_d = 59.2 MWh (`no_eta`: 55 MWh).

**Two-sided Regulation** (`engine_reg_down = true`, the reading `faq_2s`). The FAQ lists
Regulation with the upward products only (Q8), but the market rules limit Regulation on both
sides (RC390 D.19A.4). Under this reading Regulation must also be deliverable downwards from
the headroom below S_max, in addition to the upward row of the chosen form:

    η_c (g + β_R) − d / η_d ≤ (S_max − S_t) / h                                          (27d)

The engine divides (27d) by η_c, so it is g + β_R − d / (η_c η_d) ≤ (S_max − S_t) / (η_c h),
the same right-hand side as the charge row (27). A discharge relaxes (27d), a charge
tightens it. With Regulation alone, the two rows give β_R ≤ min(U_t, (S_max − S_t)/(η_c h)),
which is largest at

    S* = (S_max + S_min η²) / (1 + η²) = 53.65 MWh   (η = η_c = η_d = √0.85),            (27e)

where both rows allow 89.7 MW. At S_t = 60 MWh the down row allows 75.9 MW, at 50 MWh the
up row binds (83.0 MW). (27d) credits a discharge with d/(η_c η_d) of headroom. A stricter,
"physical" reading would count only the net power taken in when Regulation-down is
activated while discharging, g − d + β_R ≤ (S_max − S_t)/(η_c h); the engine does not
implement it, and its cost to the submitted plan is reported in
[`market_model.md`](market_model.md). In `post` mode (28d) follows (28): if g′ + β_R exceeds
(S_max − S_t)/(η_c h) + d′/(η_c η_d), the excess is removed from the charge and Regulation in
the same order (`pro_rata`: both in proportion; `energy_first`: the charge first;
`as_first`: Regulation first), and the reserves are then cut pro rata if the smaller charge
tightens (7f) or (26). The price taker with (27d) solves one small LP per direction, since
the discharge term breaks the greedy order.

*Where the rows act* (`engine_soc_where`): `in_lp` adds (24)–(27) to the clearing LP, so the
prices reflect the cut (our cut Regulation is replaced by the next generator offer). `post`
clears without them, then cuts the BESS awards and settles them at the cleared prices:

    g' = min(g, (S_max − S_t)/(η_c h)),   d' = min(d, (S_t − S_min) η_d / h),
    L = U_t (+ g' for net), and L ← min(L, P_max + g') under (7f);
    if d' + Σ_k β_k > L, cut the excess  pro_rata | energy_first | as_first               (28)

`pro_rata` scales d' and every β_k by the same factor; `energy_first` cuts d' first, then the
reserves pro rata; `as_first` cuts the reserves pro rata first, then d'. The generator ramp
state of the next period is the LP's dispatch.

*SOC* is carried from the final scheduled quantities, without feedback to the bids:

    S_{t+1} = S_t + h (η_c g_t − d_t / η_d),   S_1 = 50 MWh (FAQ Q5)                      (29)

so (27) keeps 5 ≤ S_t ≤ 95 in every period.

**Settlement** (FAQ Q4) on the final scheduled quantities:

    revenue_t = h [ π_E (d_t − g_t) + π_P β_P + π_C β_C + π_R β_R ]                         (30)

**Strict ties** (`engine_tie = "strict"`, FAQ Q16: a discharge clears only if its offer is
below the price, a charge only if above). In the LP a band offered exactly at the clearing
price can be the marginal band and clear in part. With `strict`, any BESS band cleared at
|o_j − π| ≤ 10⁻⁶ is removed and the period re-cleared, until none is left (the price then
moves to the next offer; the removed band is not offered again in that period).

**Price taker under the FAQ rows.** With `capacity = "faq_signed"` (and optional SOC caps)
`price_taker_clear` maximises Σ margin × MW over in-the-money bands subject to (7f)–(8f) and
(24)–(27), exactly: on the discharge side every row has unit coefficients, so filling bands
by decreasing margin within min(P_max, U_t) (discharge also within min(P_max, (27))) is
optimal; on the charge side every in-the-money charge band is taken first (it only loosens
the shared rows) up to min(P_max, (27)), and the reserves then fill min(P_max + g, U_t (+ g
for net)) by margin. The side with the larger surplus is scheduled (11f). `post` applies (28)
to the awards without the caps.

### Solver

HiGHS 1.16.0 through `highspy` (simplex, presolve off, one thread, `random_seed = 0`).
One model is built per (facilities, bands) shape and reused; each call changes costs, bounds
and row bounds. The planner's forecasts use `warm_start=False`, so a forecast never depends
on solve history. Any status other than optimal, after one cold retry, raises `EngineError`,
as does any non-finite input. A solve takes about 0.4 ms; the November plan needs about
340,000 of them.

---

## 2. Bid planner (`planner.py`, `soc.py`, `strategy_full.py`)

The planner chooses, for every period t of the month, a signed energy action x_t (MW;
x > 0 discharges, x < 0 charges). The bid for period t is x_t as one fixed energy band that
always clears (discharge at 0.01, charge at 3000), plus reserves at 0.01: under the legacy
objective (13) Regulation 100 − |x_t|; under the FAQ objective (the default, (31)–(35))
the Regulation and stacked reserve that the SOC at the start of t supports.
Because every band clears, the SOC path is known without feedback from EMA.

### Offered-capacity rule (strict reading)

In every period, for every bid:

    Σ_bands |q^E| + Σ_{k, bands} q^k ≤ P_max = 100 MW                                     (12)

With one energy band and Regulation filling the rest, (12) holds with equality:
|x_t| + (100 − |x_t|) = 100. `bids.check_capacity` enforces (12) for every bid built.

**FAQ reading (default, `capacity_rule = "faq"`).** EMA's FAQ (Q11, Q12) counts a charge with
a negative sign and limits each energy direction separately. With D, G the offered discharge
and charge MW and Q_k the offered MW of reserve k, the builders and the validator require, for
every energy direction that is offered,

    D + Σ_k Q_k ≤ P_max  (if D > 0),   −G + Σ_k Q_k ≤ P_max  (if G > 0),   Σ_k Q_k ≤ P_max  (if D = G = 0),
    D ≤ P_max,   G ≤ P_max                                                                (12f)

so −100 MW of Energy with 200 MW of reserves is allowed (Q11's example). A bid that offers
both directions is held to its discharge side, the conservative reading of Q11's "net sum"
when either direction may be scheduled. Offer prices must lie in [0, 4500] S$/MWh (Q14;
`offer_price_min`, `offer_price_max`). The legacy objective below satisfies (12) and hence
(12f); the FAQ objective uses (12f).

### Action values with price impact

For period t, a decision time τ and forecast inputs (net demand D̂_t, expected outage), the
forecast offer stack is cleared by LP (1)–(10) with our offer inside it, at a ladder of
13 energy levels L = {−100, −75, −50, −35, −20, −10, 0, 10, 20, 35, 50, 75, 100} MW. The
prices are averaged over the forecaster's 9 net-demand error nodes ε_n:

    Ē_t(x) = (1/9) Σ_n π_E(t; D̂_t − ε_n, x),   R̄_t(x) likewise for Regulation,   x ∈ L

and interpolated linearly between ladder levels. The value of action x is

    F_t(x) = h · ( x · Ē_t(x) + (P_max − |x|) · R̄_t(x) )                                 (13)

Averaging over the nodes turns one merit-order step into an expected price curve. Including
our offer in the LP gives the planner our own price impact.

### SOC under every efficiency convention

EMA has not said how the 85 % round-trip loss is split. For a convention (η_c, η_d) with
η_c η_d = η = 0.85, the SOC after period t is

    SOC_t = SOC_{t−1} + h (η_c · chg_t − dis_t / η_d),   chg_t = max(−x_t, 0),  dis_t = max(x_t, 0)   (14)

Write N_t = h Σ_{τ≤t} (chg_τ − dis_τ / η), the grid-side stored energy. Then SOC_t = s_0 +
η_c N_t for every convention. The planner's state is the planning coordinate

    Y_t = s_0 + N_t                                                                      (15)

SOC is linear in η_c, so over the conventions in the plan the highest and the lowest SOC both
use the largest charge efficiency η_c,max, and one bound on Y_t covers every convention:

    s_0 + (SOC_min + m − s_0) / η_c,max ≤ Y_t ≤ s_0 + (SOC_max − m − s_0) / η_c,max
        ⇔   SOC_min + m ≤ SOC_t ≤ SOC_max − m for every convention                         (16)

with SOC_min = 5 MWh, SOC_max = 95 MWh and margin m (`soc_margin_mwh` = 2 MWh, or the
strategy's `plan_margin_mwh`). Under the three-convention envelope of the legacy objective
η_c,max = 1, so Y_t is the binding SOC itself and (16) reads SOC_min + m ≤ Y_t ≤ SOC_max − m.
The FAQ objective plans under EMA's square-root convention only (FAQ Q7, η_c = η_d = √0.85).

The Y grid has a step of 0.5 MWh and holds s_0. Actions are exact Y steps whose MW land on
the 0.1 MW bid resolution: charge in 2 MW steps, discharge in 1.7 MW steps. So the bid
quantities reproduce the planned path exactly, and `plan_month` re-checks (14) under each
convention of the plan separately.

### Ramp limit

RC383 D.19.1.1A / D.19.1.2A apply up and down ramp limits to energy storage. The plan keeps

    |x_t − x_{t−1}| ≤ ρ,   x_0 = 0 (the month starts from an idle schedule)              (17)

with ρ = `bess_ramp_mw` = 42 MW (assumption: the generators' 0.42 × 100 MW per period).
ρ = 0 switches the limit off.

### Size caps and bans

    −c_cap ≤ x_t ≤ d_cap(t),   d_cap(t) = 100 MW in event windows, else 50 MW,   c_cap = 50 MW   (18)

    x_t ≥ 0   if t is in a calendar event window (11-day or 19-day cycle),
              or if the forecast capacity margin at t is below 300 MW                    (19)

The margin is nominal capacity − (net demand + outage) − reserve requirements.

**Optional overnight recharge exception** (`event_recharge`, default `"none"`, so (19) holds
as written). With `"overnight"`, the event part of (19) is lifted in period t if

    t ∈ W_19 \ W_11,   hour(t) ∈ [h_0, h_1),   Ê_t(0) ≤ p_rech                              (19a)

where W_19 and W_11 are the windows of the cycle that carries the surge window (19-day) and
of the other cycles (11-day), [h_0, h_1) = `event_recharge_hours` = [0, 7) by period start,
Ê_t(0) is the forecast energy price at x = 0 of the ladder the programme is solving with
(month-ahead or day-ahead, so it is legal at that decision time), and p_rech =
`event_recharge_max_price` = 350 S$/MWh. `"overnight_all"` drops the "\ W_11". The margin
ban of (19) still applies. A charge allowed by (19a) costs an extra hurdle

    F_t(a) ← F_t(a) − κ · h · max(−x_a, 0)   for t eligible under (19a)                     (13a)

with κ = `event_recharge_hurdle` (default 0), and the guard (23) cancels it if the lead-2 h
price is above min(400, p_rech).

**Optional event-window bias correction** (`event_bias`, default `"none"`). The day-ahead
energy forecast is biased low inside the 19-day surge window and slightly high elsewhere in
event windows ([`strategy.md`](strategy.md)). With `"residual"`, every ladder (month-ahead,
day-ahead and, with `refine = "lead2"`, lead-2 h) is shifted by a bucket correction δ_t at
every level before the values (13) are formed:

    Ē_t(x) ← Ē_t(x) + δ_{b(t)},   δ_b = n_b / (n_b + k) · mean_{s ∈ S_b} clip(π_E(s) − Ê_s, ±c)     (13b)

Here b(t) is the bucket of period t: the event cycle whose window holds t, the calendar day
of t counted from the event's onset day (0, 1, 2), whether t is in the learned surge window,
and the `event_bias_hours` (3 h) block of t's start time; δ = 0 outside event windows, where
two cycles' windows overlap, and in buckets without residuals. S_b holds the periods of past
event days in bucket b whose clearing ended before the fit cut, π_E(s) is their actual
price and Ê_s the node-averaged forecast price of the stack *without* our offer, backcast
from the inputs as of that day's own day-ahead decision time (00:00 of the day before) with
the forecaster fitted at the cut; c = `event_bias_clip` = 500 S$/MWh and k =
`event_bias_shrink` = 0. The guard (23) compares the lead-2 h price plus δ_t with its
threshold, and (19a) uses the corrected Ê_t(0). Because δ is the same at every level, our
price impact (the slope of Ē_t in x) is unchanged; (13b) adds h · x · δ to the value of an
action.

### Terminal SOC

The month ends with SOC ≥ `terminal_soc_frac` × 100 MWh = 50 MWh under every convention:

    Y_T ≥ y_term,   y_term = s_0 + (s_tgt − s_0) / η_c,max if s_tgt ≤ s_0, else s_0 + (s_tgt − s_0) / η_c,min   (20)

### Dynamic programme

With the ramp limit, the state is (Y, previous action a′). The recursion is

    V_t(Y, a′) = max_{a ∈ A_t, |x_a − x_a′| ≤ ρ}  F_t(a) + V_{t+1}(Y + ΔY(a), a)            (21)

Here A_t holds the actions allowed by (16), (18), (19) and (19a). V_{T+1}(Y, ·) = 0 if Y ≥ y_term,
and −∞ otherwise (20). Ties go to the lowest action index; idle is index 0, so it wins a tie.

The programme runs at two horizons:

- **Month-ahead.** One decision at the gate of the month's first period, with the calendar's
  event days. It gives the continuation value V^MA at the end of every day.
- **Daily.** Day D's plan is decided at 00:00 of D−1, from day-ahead values (13). It uses (21)
  with the terminal value V_end = V^MA at the end of day D:

      V^D_{end}(Y, a′) = V^MA_{t_D + 1}(Y, a′)                                           (22)

  If (22) is unreachable from the current state, the plan is made to the nearest reachable
  state, with a warning.

### Guard at each period's gate

At T − 65 min, the lead-2 h forecast for T (T's own pre-dispatch vintage) cancels a planned
charge if it forecasts any of these: a margin under 300 MW, a reserve shortfall, or an energy
price above 400 S$/MWh. The replacement is the least-charging action that still satisfies
(17), and from which (20) stays reachable under V^D:

    a_T ← argmax { x_a : x_planned ≤ x_a ≤ 0, |x_a − x_{T−1}| ≤ ρ, V^D_{T+1}(Y + ΔY(a), a) > −∞ },  a ≠ a_planned   (23)

If no such action exists, the planned charge is kept and tagged `guard_blocked`. In August to
October and in November the guard never fired.

### FAQ objective (default, Eq. (31)–(35))

EMA's engine schedules the reserves of a period only up to what the SOC at its start can
deliver (FAQ Q8/Q9, rows (7f) and (24) of section 1), so the value of a period depends on
the SOC, not only on the energy action. The objective `objective = "faq"` (the default;
`"legacy"` is (13)) makes the stage value state-dependent. The start-of-period SOC of a grid
state is the SOC under EMA's convention:

    S_t(Y) = s_0 + η (Y − s_0),   η = √0.85                                               (31)

*Forecast prices.* The forecast stack is cleared, as for (13), at the ladder levels x with
our FAQ offer inside: x as an always-clearing energy band, Regulation min(P_max, P_max − x)
and, while charging, a stacked reserve k (`faq_stack`, Contingency by default) of −x MW, all
at the floor price (Q11/Q12). This gives the node-averaged prices Ē_t(x), R̄_t(x) and K̄_t(x),
interpolated between levels:

    our ladder offer at x:  energy x,  Regulation min(P_max, P_max − x),  k: max(−x, 0)        (32)

*Reserve MW at a state.* For state Y and action x (d = max(x, 0), g = max(−x, 0)), the
signed row (7f) and the strict upward cap (24), with the plan's margin m, leave the room A₁;
the two-sided reading (27d) also holds Regulation to A₂:

    A₁ = [ min( P_max − x,  (S − S_min − m) η / h − d ) ]⁺
    A₂ = [ (S_max − m − S) / (η h) + d / η² − g ]⁺          (one-sided reading: A₂ = ∞)
    alloc(A₂, o_R, o_K):  if R̄ ≥ K̄:  R = min(A₁, A₂, o_R, P_max),  K = min(A₁ − R, o_K, P_max)
                          else:      K = min(A₁, o_K, P_max),      R = min(A₁ − K, A₂, o_R, P_max)   (33)

The dearer product is served first, as the clearing LP does with two always-clearing offers.
The offered MW (o_R, o_K) are (`faq_offer`) `one_sided`: alloc(∞, ∞, ∞), the most the
one-sided rows schedule, so a one-sided engine at the planned efficiency η = √0.85 does not
cut them; `two_sided`: alloc(A₂, ∞, ∞), which none of the twelve FAQ engine variants cuts at
η = √0.85 (an engine efficiency slightly below √0.85, or the tighter "physical" down row
g − d + R ≤ (S_max − S)/(η h), cuts small amounts; [`market_model.md`](market_model.md),
"The FAQ-aware plans under every variant"); `union`: the one-sided R with the larger K of the two, held
to the signed row (min(max(K₁, K₂), P_max − x − R)), which a one-sided engine may cut. Under
reading j the engine then schedules (R_j, K_j) = alloc(A₂ⱼ, o_R, o_K), with A₂₁ = ∞ and
A₂₂ = A₂.

*Stage value.* With p = `p_reg_two_sided`, the probability of the two-sided reading,

    F_t(Y, x) = h [ x Ē_t(x) + (1 − p)(R̄_t(x) R₁ + K̄_t(x) K₁) + p (R̄_t(x) R₂ + K̄_t(x) K₂) ] − hurdle   (34)

With p = `"maxmin"` the offers are `two_sided` whatever `faq_offer` says (the plan info
records the effective mode as `faq.offer`), both readings schedule the same MW, and (34)
values them (R₁ = R₂, K₁ = K₂): the plan that maximises the revenue it is sure of under
both readings, period by period.

*Programme and bids.* The recursion (21) runs unchanged with F_t(Y, a) in place of F_t(a)
(month-ahead and daily, with the ramp limit (17), the bans (18)–(19), the guard (23) and the
terminal SOC (20) under the square-root convention):

    V_t(Y, a′) = max_{a ∈ A_t, |x_a − x_a′| ≤ ρ}  F_t(Y, a) + V_{t+1}(Y + ΔY(a), a)           (35)

The bid of period t is the energy x_t as one always-clearing band, Regulation ⌊o_R⌋ and the
stacked reserve ⌊o_K⌋ (rounded toward zero to 0.1 MW) at the AS floor price, at the planned
start state of t. Since o_R + o_K ≤ A₁ ≤ P_max − x, every bid satisfies (12f), and with
`one_sided` offers d + o_R + o_K ≤ (S − S_min − m) η / h, so no one-sided engine variant
(in the LP or after clearing, in any cut order) cuts the energy or the reserves; the SOC
path is the planned one. Period 1 starts at 50 MWh, where A₁ ≤ 83.0 − 1.84 m MW; the
programme charges early when the reserve value of a higher SOC exceeds the cost.

### Information timing

Every input to (13) and (23) is read through `InfoSet` at its decision time. The
corrections δ of (13b) are computed at the fit cut (before every decision time of the month)
from clearing periods that ended before it, and recorded as `eventbias.fit`. Pre-dispatch
rows must be issued by T − 65 min, offer-stack rows published by T − 65 min (published =
corrected trading-period time + 28 days, EMA's notice of 4 Dec 2026; so a stack row is usable
for T iff ts + 28 d ≤ T − 65 min), and training
clearing rows must belong to periods that ended before the decision time. The planner audits
the issue time of its own inputs (`planner.<kind>.inputs`). `generate` ends with
`assert_no_leak()`.
