"""Run configuration for the BESS bidding package.

All parameters live in one frozen dataclass, :class:`Config`. Defaults follow the EMA
hackathon specification (100 MW / 100 MWh, SOC 5-95 %, 85 % round trip, initial SOC 50 %,
30-minute periods), the Phase A findings (strict capacity rule, 65-minute gate closure) and
EMA's notice of 4 Dec 2026 (an offer-stack row is published at its trading period + 28 days).

Overrides come from an optional TOML or JSON file (``config/default.toml`` lists every key
with its default). The file may be flat (``soc_margin_mwh = 3.0``) or grouped in tables
(``[bess] soc_margin_mwh = 3.0``); table names are ignored and keys are merged. Unknown keys
raise ``ValueError`` so typos never pass silently.

The one reserved table is ``[strategy]``: ``[strategy.<name>]`` holds the parameters of the
strategy registered as ``<name>`` (``[strategy.full]`` sets
:class:`bessbid.strategy_full.FullParams`). :func:`load_config` ignores it and
:func:`load_strategy_options` returns it.
"""

from __future__ import annotations

import dataclasses
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "Config",
    "load_config",
    "load_strategy_options",
    "read_config_file",
    "config_from_mapping",
    "coerce_fields",
    "CAPACITY_RULES",
    "STACK_PUB_RULES",
    "STRATEGY_TABLE",
    "ENGINE_CAPACITY_RULES",
    "ENGINE_SOC_RULES",
    "ENGINE_SOC_FORMS",
    "ENGINE_SOC_WHERE",
    "ENGINE_SOC_CUTS",
    "ENGINE_TIES",
]

#: Reserved config-file table holding per-strategy parameters (``[strategy.full]``).
STRATEGY_TABLE = "strategy"

#: Readings of "combined capacity offered across Energy and AS must not exceed 100 MW".
#: ``strict``: sum |energy band MW| + sum of all AS band MW <= power_mw (our default).
#: ``max_side``: max(total charge MW, total discharge MW) + sum AS MW <= power_mw.
#: ``physical``: the clearing engine's BESS rows, discharge MW + sum AS MW <= power_mw and
#: charge MW + Regulation MW <= power_mw (Primary/Contingency may sit on top of charging).
CAPACITY_RULES = ("faq", "strict", "max_side", "physical")

#: When does an offer-stack row become usable? (It is usable for the period starting at T
#: iff that time <= T - gate_closure_min.)
#: ``ts_plus_28d`` (default): the corrected trading-period time + exactly 28 days, the
#: assumed_publication_time_sgt column ignored (EMA's notice of 4 Dec 2026, e.g.
#: 3 Jun 2026 00:00 -> 1 Jul 2026 00:00, 4 Oct 2026 00:00 -> 1 Nov 2026 00:00).
#: ``column``: the file's assumed_publication_time_sgt (= ts + 28 d 8 h in every EMA row),
#: the conservative reading used before that notice (8 h later than ``ts_plus_28d``).
#: ``latest``: the later of the two (equal to ``column`` on the EMA files).
STACK_PUB_RULES = ("ts_plus_28d", "column", "latest")

#: BESS rows of the clearing replica (engine, backtest, planner values; docs/formulation.md).
#: ``physical`` (default, the pre-FAQ engine): discharge + P + C + R <= P_max and
#: charge + R <= P_max (Eq. (7)-(8)).
#: ``faq_signed`` (EMA FAQ Q11/Q12): discharge - charge + P + C + R <= P_max, discharge <= P_max,
#: charge <= P_max, and only one of charge/discharge is scheduled (Eq. (7f)-(8f)).
ENGINE_CAPACITY_RULES = ("physical", "faq_signed")
#: SOC-limited scheduling in the backtest (EMA FAQ Q8/Q9): ``none`` (default, the pre-FAQ
#: evaluator) or ``faq`` (scheduled MW limited by the SOC at the start of each period).
ENGINE_SOC_RULES = ("none", "faq")
#: Form of the upward SOC cap (Eq. (24)-(26)): ``strict`` = discharge + P + C + R <=
#: (SOC - SOC_min) * eta_d / h; ``no_eta`` = the same without eta_d (FAQ Q8's example is
#: "before accounting for discharge efficiency"); ``net`` = max(0, discharge - charge + P + C
#: + R) <= (SOC - SOC_min) * eta_d / h (reducing a charge needs no stored energy, FAQ Q11).
ENGINE_SOC_FORMS = ("strict", "no_eta", "net")
#: Where the SOC caps act: ``in_lp`` (rows of the clearing LP, so prices reflect them) or
#: ``post`` (clear without them, then cut the BESS awards and settle at the cleared prices).
ENGINE_SOC_WHERE = ("in_lp", "post")
#: Order of the ``post`` cuts: ``pro_rata`` (discharge and every reserve in proportion),
#: ``energy_first`` (discharge first, then reserves pro rata), ``as_first`` (reserves pro
#: rata first, then discharge).
ENGINE_SOC_CUTS = ("pro_rata", "energy_first", "as_first")
#: Maker-mode ties: ``lp`` (default: the LP may clear a BESS band at exactly the clearing price
#: as the marginal band) or ``strict`` (FAQ Q16: a band at exactly the clearing price is not
#: cleared; it is removed and the period re-cleared).
ENGINE_TIES = ("lp", "strict")


def _default_conventions(rte: float = 0.85) -> tuple[tuple[float, float], ...]:
    s = math.sqrt(rte)
    return ((1.0, rte), (s, s), (rte, 1.0))


@dataclass(frozen=True)
class Config:
    # ---- BESS (EMA Assumptions sheet) -------------------------------------------------
    power_mw: float = 100.0
    energy_mwh: float = 100.0
    soc_min_frac: float = 0.05
    soc_max_frac: float = 0.95
    round_trip_eff: float = 0.85
    initial_soc_frac: float = 0.50
    period_hours: float = 0.5
    #: (eta_charge, eta_discharge) pairs the plan must stay feasible under. EMA has not
    #: said how the 85 % loss is split, so SOC must hold for every convention listed.
    efficiency_conventions: tuple[tuple[float, float], ...] = field(
        default_factory=_default_conventions
    )
    #: SOC safety margin kept inside [soc_min, soc_max] by planners (MWh).
    soc_margin_mwh: float = 2.0
    #: Minimum SOC at the end of the month (fraction); EMA has not set one.
    terminal_soc_frac: float = 0.50

    # ---- Offer prices ---------------------------------------------------------------------
    #: Price of an always-clearing discharge band (clears when offer < clearing price).
    #: 0.01 rather than 0.00: the template's number format shows zero as '-', which a reader
    #: could take for a blank cell. Far below any energy price seen in training.
    discharge_floor_price: float = 0.01
    #: Price of an always-clearing charge band (clears when offer > clearing price).
    #: Well above any energy price seen in training, and below the 4500 price limit.
    charge_cap_price: float = 3000.0
    #: Price used for always-clearing AS bands (0.01, not 0.00, for the same display reason;
    #: below every reserve price seen in training).
    as_floor_price: float = 0.01
    #: Bounds the builders and the validator accept for any offer price: EMA's FAQ Q14,
    #: [0, 4500] S$/MWh inclusive, no negative prices.
    offer_price_min: float = 0.0
    offer_price_max: float = 4500.0

    # ---- Template / rule interpretation ------------------------------------------------
    #: Offered-MW rule (docs/formulation.md Eq. (12f)): "faq" (FAQ Q11/Q12: in each energy
    #: direction offered, signed energy MW + all AS MW <= power_mw; each direction <= power_mw);
    #: "strict" (sum |energy MW| + all AS MW <= power_mw), "max_side", "physical".
    capacity_rule: str = "faq"
    #: MW quantities are rounded toward zero to this resolution, so rounding can never
    #: push an offer over the capacity limit.
    mw_resolution: float = 0.1
    max_energy_bands: int = 10
    max_as_bands: int = 5
    #: Require strictly increasing prices within a row (equal prices are merged by the
    #: builders, so this only bites on hand-made tables).
    strict_ascending: bool = True

    # ---- Information rules ---------------------------------------------------------------
    gate_closure_min: int = 65
    #: See :data:`STACK_PUB_RULES`; EMA's rule since 4 Dec 2026 is ``ts_plus_28d``.
    stack_pub_rule: str = "ts_plus_28d"
    #: Strict reading: only period T's own pre-dispatch rows, with these leads (hours),
    #: preferred in this order.
    predispatch_leads: tuple[float, ...] = (2.0, 3.0)
    strict_predispatch: bool = True
    #: Offer stacks before this date are an exact copy of later data (June == July) and
    #: must not enter fits.
    stack_fit_start: str = "2026-07-01"

    # ---- Market model constants (used by engine / backtest modules) ----------------------
    shortfall_price_primary: float = 750.0
    shortfall_price_contingency: float = 1000.0
    shortfall_price_regulation: float = 1200.0
    voll: float = 4500.0
    ramp_up_frac: float = 0.42
    #: Largest change of the BESS energy schedule from one period to the next (MW), the
    #: ESS up/down ramp constraints of RC383 (D.19.1.1A/D.19.1.2A). EMA has not stated a
    #: ramp rate for the hypothetical BESS; the default mirrors the generators' ramp in the
    #: replicated engine (0.42 x 100 MW per period). 0 = no limit.
    bess_ramp_mw: float = 42.0

    # ---- Evaluation engine (EMA FAQ of 4 Dec 2026; defaults = the pre-FAQ engine) -------
    #: See :data:`ENGINE_CAPACITY_RULES`.
    engine_capacity: str = "physical"
    #: See :data:`ENGINE_SOC_RULES`.
    engine_soc: str = "none"
    #: See :data:`ENGINE_SOC_FORMS`.
    engine_soc_form: str = "strict"
    #: See :data:`ENGINE_SOC_WHERE`.
    engine_soc_where: str = "in_lp"
    #: See :data:`ENGINE_SOC_CUTS`.
    engine_soc_cut: str = "pro_rata"
    #: See :data:`ENGINE_TIES`.
    engine_tie: str = "lp"
    #: Two-sided Regulation (with ``engine_soc='faq'``): Regulation also needs headroom below
    #: SOC_max, eta_c (charge + R) - discharge / eta_d <= (SOC_max - SOC) / h (the down-side
    #: reading, cf. RC390 D.19A.4), in addition to the upward row of ``engine_soc_form``.
    engine_reg_down: bool = False

    # ---- Run ---------------------------------------------------------------------------
    month: str = "2026-11"
    #: Fixed workbook created/modified time, so identical inputs give identical bytes.
    fixed_timestamp: str = "2026-11-01T00:00:00"

    def __post_init__(self) -> None:
        errs = []
        if self.capacity_rule not in CAPACITY_RULES:
            errs.append(f"capacity_rule must be one of {CAPACITY_RULES}, got {self.capacity_rule!r}")
        if self.stack_pub_rule not in STACK_PUB_RULES:
            errs.append(f"stack_pub_rule must be one of {STACK_PUB_RULES}, got {self.stack_pub_rule!r}")
        for name, allowed in (("engine_capacity", ENGINE_CAPACITY_RULES), ("engine_soc", ENGINE_SOC_RULES),
                              ("engine_soc_form", ENGINE_SOC_FORMS), ("engine_soc_where", ENGINE_SOC_WHERE),
                              ("engine_soc_cut", ENGINE_SOC_CUTS), ("engine_tie", ENGINE_TIES)):
            if getattr(self, name) not in allowed:
                errs.append(f"{name} must be one of {allowed}, got {getattr(self, name)!r}")
        if self.engine_reg_down and self.engine_soc != "faq":
            errs.append("engine_reg_down needs engine_soc = 'faq'")
        if not 0 <= self.soc_min_frac < self.soc_max_frac <= 1:
            errs.append("need 0 <= soc_min_frac < soc_max_frac <= 1")
        if not self.soc_min_frac <= self.initial_soc_frac <= self.soc_max_frac:
            errs.append("initial_soc_frac must lie in [soc_min_frac, soc_max_frac]")
        if not 0 < self.round_trip_eff <= 1:
            errs.append("round_trip_eff must be in (0, 1]")
        for ec, ed in self.efficiency_conventions:
            if not (0 < ec <= 1 and 0 < ed <= 1) or abs(ec * ed - self.round_trip_eff) > 1e-9:
                errs.append(
                    f"efficiency convention ({ec}, {ed}) must have eta_c*eta_d == round_trip_eff"
                )
        if self.bess_ramp_mw < 0:
            errs.append("bess_ramp_mw must be >= 0 (0 = no limit)")
        if self.mw_resolution <= 0:
            errs.append("mw_resolution must be > 0")
        if self.gate_closure_min < 0:
            errs.append("gate_closure_min must be >= 0")
        if self.discharge_floor_price >= self.charge_cap_price:
            # Not a template rule (one period never holds both), but it signals a typo.
            errs.append("discharge_floor_price must be below charge_cap_price")
        for name in ("discharge_floor_price", "charge_cap_price", "as_floor_price"):
            v = getattr(self, name)
            if not self.offer_price_min <= v <= self.offer_price_max:
                errs.append(f"{name}={v} outside [offer_price_min, offer_price_max]")
            if abs(v * 100 - round(v * 100)) > 1e-9:
                errs.append(f"{name}={v} is not a whole number of cents")
        if errs:
            raise ValueError("invalid Config: " + "; ".join(errs))

    # ---- Derived quantities --------------------------------------------------------------
    @property
    def soc_min_mwh(self) -> float:
        return self.soc_min_frac * self.energy_mwh

    @property
    def soc_max_mwh(self) -> float:
        return self.soc_max_frac * self.energy_mwh

    @property
    def initial_soc_mwh(self) -> float:
        return self.initial_soc_frac * self.energy_mwh

    @property
    def period_minutes(self) -> int:
        return int(round(self.period_hours * 60))

    def replace(self, **changes: Any) -> "Config":
        return dataclasses.replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["efficiency_conventions"] = [list(x) for x in self.efficiency_conventions]
        d["predispatch_leads"] = list(self.predispatch_leads)
        return d


def coerce_fields(cls, values: Mapping[str, Any], what: str) -> dict[str, Any]:
    """Check ``values`` against the fields of dataclass ``cls`` and convert TOML/JSON types.

    Unknown keys raise ``ValueError``. Whole numbers given for float fields become floats
    (``50`` -> ``50.0``), so a config file never changes a value's type; lists become
    tuples for tuple fields (nested lists of numbers become tuples of floats)."""
    fields = {f.name: str(f.type) for f in dataclasses.fields(cls)}
    unknown = sorted(set(values) - set(fields))
    if unknown:
        raise ValueError(f"unknown {what} keys: {unknown}")
    out: dict[str, Any] = {}
    for k, v in values.items():
        t = fields[k]
        if t.startswith("tuple") and isinstance(v, (list, tuple)):
            v = tuple(tuple(float(y) for y in x) if isinstance(x, (list, tuple)) else float(x) for x in v)
        elif "float" in t and isinstance(v, int) and not isinstance(v, bool):
            v = float(v)
        elif t == "int" and isinstance(v, float) and v.is_integer():
            v = int(v)
        out[k] = v
    return out


def _flatten(d: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        if isinstance(v, Mapping):
            for k2, v2 in _flatten(v).items():
                if k2 in out:
                    raise ValueError(f"config key {k2!r} given twice")
                out[k2] = v2
        else:
            if k in out:
                raise ValueError(f"config key {k!r} given twice")
            out[k] = v
    return out


def config_from_mapping(d: Mapping[str, Any], base: Config | None = None) -> Config:
    """Apply a (possibly nested) mapping of overrides to ``base`` (default Config()). A
    top-level ``strategy`` table (strategy parameters) is skipped."""
    base = base or Config()
    flat = _flatten({k: v for k, v in d.items() if k != STRATEGY_TABLE})
    return dataclasses.replace(base, **coerce_fields(Config, flat, "config"))


def read_config_file(path: str | Path) -> dict[str, Any]:
    """Parse a ``.toml`` or ``.json`` config file into a dict (no validation)."""
    p = Path(path)
    text = p.read_bytes()
    if p.suffix.lower() == ".json":
        data = json.loads(text.decode("utf-8"))
    elif p.suffix.lower() == ".toml":
        try:
            import tomllib  # Python >= 3.11
        except ModuleNotFoundError:  # pragma: no cover - Python 3.10
            try:
                import tomli as tomllib  # type: ignore[no-redef]
            except ModuleNotFoundError as e:
                raise RuntimeError("TOML config needs Python >= 3.11 or the tomli package; use JSON") from e
        data = tomllib.loads(text.decode("utf-8"))
    else:
        raise ValueError(f"config file must be .toml or .json: {p}")
    if not isinstance(data, Mapping):
        raise ValueError("config file must hold a table/object at top level")
    return dict(data)


def load_config(path: str | Path | None = None) -> Config:
    """Default Config, with overrides from a ``.toml`` or ``.json`` file if given."""
    if path is None:
        return Config()
    return config_from_mapping(read_config_file(path))


def load_strategy_options(path: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """The ``[strategy.<name>]`` tables of a config file: {strategy name: {key: value}}.
    Empty without a file or without a ``[strategy]`` table."""
    if path is None:
        return {}
    tab = read_config_file(path).get(STRATEGY_TABLE, {})
    if not isinstance(tab, Mapping) or not all(isinstance(v, Mapping) for v in tab.values()):
        raise ValueError("the [strategy] table must hold one sub-table per strategy, e.g. [strategy.full]")
    return {str(k): dict(v) for k, v in tab.items()}
