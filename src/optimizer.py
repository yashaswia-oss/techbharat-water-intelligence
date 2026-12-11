"""
src/optimizer.py — LP-Based Replenishment Scheduler (Track B)
AI-Based Water Demand, Supply & Storage Optimisation | TechBharat C2-21
Student: Bera Yashwant Pavan Kumar

PuLP linear programme that schedules daily pumping volumes to minimise
unmet demand while keeping overhead-tank storage within [20%, 95%] bounds.

Objective (minimise):
  λ₁·Σ unmet_d  +  λ₂·Σ pump_d  +  λ₃·Σ overflow_d

Constraints enforced
--------------------
  • 0 ≤ pump_d ≤ min(supply_d, daily_pump_limit)
  • delivered_d ≤ demand_d  (can't deliver more than demanded)
  • delivered_d ≤ pump_d + storage_{d-1}  (mass conservation)
  • LOW_SP·cap ≤ storage_d ≤ HIGH_SP·cap
  • Mass balance + overflow via big-M linearisation

PuLP API compatibility
----------------------
Works with PuLP 2.x (CBC) and PuLP 4.x (HiGHS). The version is detected
at import time; the correct variable-creation and solver APIs are used
automatically via the ``_make_var`` / ``_solve`` helpers.
"""

from __future__ import annotations

import numpy as np

try:
    import pulp  # type: ignore

    _PULP_AVAILABLE = True
    _PULP_VER = tuple(int(x) for x in pulp.__version__.split(".")[:2])
except ImportError:
    _PULP_AVAILABLE = False
    _PULP_VER = (0, 0)

# ---------------------------------------------------------------------------
# Physical set-points
# ---------------------------------------------------------------------------
LOW_SP  = 0.20   # 20 % — minimum safe operating level
HIGH_SP = 0.95   # 95 % — maximum safe operating level

# Default penalty weights (strict hierarchy: shortage >> bound breach >> overflow >> tariff-weighted pump)
LAMBDA_SHORTAGE     = 10_000.0
LAMBDA_BOUND_BREACH = 500.0
LAMBDA_OVERFLOW     = 200.0
LAMBDA_PUMP         = 1.0


# ---------------------------------------------------------------------------
# PuLP version-aware helpers
# ---------------------------------------------------------------------------

def _make_var(prob, name: str, lb: float, ub: float | None = None,
              cat: str = "Continuous"):
    """Create an LpVariable compatible with PuLP 2.x and 4.x."""
    if _PULP_VER >= (4, 0):
        return prob.add_variable(name, lowBound=lb, upBound=ub, cat=cat)
    return pulp.LpVariable(name, lowBound=lb, upBound=ub, cat=cat)


def _solve(prob, verbose: bool) -> str:
    """Solve and return a human-readable status string."""
    if _PULP_VER >= (4, 0):
        stats = prob.solve(pulp.HiGHS(msg=verbose))
        return "Optimal" if (stats is not None and getattr(stats, "status", 0) == 1) else "Infeasible"
    prob.solve(pulp.PULP_CBC_CMD(msg=1 if verbose else 0))
    return pulp.LpStatus[prob.status]


def _val(v) -> float:
    """Return the numeric value of a decision variable."""
    if _PULP_VER >= (4, 0):
        raw = v.value()
    else:
        raw = pulp.value(v)
    return max(0.0, float(raw) if raw is not None else 0.0)


# ---------------------------------------------------------------------------
# LP Optimiser
# ---------------------------------------------------------------------------

def run_lp_optimizer(
    *,
    supply_mld: list[float] | np.ndarray,
    demand_mld: list[float] | np.ndarray,
    starting_storage_ml: float,
    storage_capacity_ml: float,
    daily_pump_limit_ml: float,
    demand_p90_mld: list[float] | np.ndarray | None = None,
    conservative_mode: bool = False,
    tariff_weights: list[float] | np.ndarray | None = None,
    lambda_shortage: float = LAMBDA_SHORTAGE,
    lambda_bound_breach: float = LAMBDA_BOUND_BREACH,
    lambda_pump: float = LAMBDA_PUMP,
    lambda_overflow: float = LAMBDA_OVERFLOW,
    verbose: bool = False,
) -> dict:
    """
    PuLP LP optimiser for multi-day replenishment scheduling.

    Parameters
    ----------
    supply_mld           : daily available reservoir supply (ML/day)
    demand_mld           : daily forecast median (P50) zone demand (ML/day)
    starting_storage_ml  : initial OHT volume (ML)
    storage_capacity_ml  : total usable OHT capacity (ML)
    daily_pump_limit_ml  : maximum daily pumping volume (ML)
    demand_p90_mld       : optional 90th-percentile peak zone demand (ML/day)
    conservative_mode    : when True, optimise against ``demand_p90_mld``
                           (or ``demand_mld`` if P90 is not supplied)
    tariff_weights       : optional per-day pumping tariff / off-peak cost multipliers
                           (lower values favour off-peak / weekend pumping windows)
    lambda_*             : objective penalty weights

    Returns
    -------
    dict: status, optimization_target, pump_ml, delivered_ml, storage_ml,
          storage_pct, overflow_ml, unmet_ml, total_unmet, total_overflow
    """
    if not _PULP_AVAILABLE:
        raise ImportError("Install PuLP: pip install pulp")

    supply = list(supply_mld)
    if conservative_mode and demand_p90_mld is not None:
        demand = list(demand_p90_mld)
    else:
        demand = list(demand_mld)
    n      = len(supply)
    cap    = storage_capacity_ml
    low_ml  = LOW_SP  * cap
    high_ml = HIGH_SP * cap
    BIG_M   = cap * 2

    if tariff_weights is None:
        tariffs = [1.0] * n
    else:
        tariffs = [float(w) for w in tariff_weights]

    prob = pulp.LpProblem("WaterReplenishment", pulp.LpMinimize)

    pump        = [_make_var(prob, f"pump_{d}",        lb=0, ub=daily_pump_limit_ml) for d in range(n)]
    delivered   = [_make_var(prob, f"delivered_{d}",   lb=0)                          for d in range(n)]
    storage     = [_make_var(prob, f"storage_{d}",     lb=0, ub=cap)                  for d in range(n)]
    unmet       = [_make_var(prob, f"unmet_{d}",       lb=0)                          for d in range(n)]
    overflow    = [_make_var(prob, f"overflow_{d}",    lb=0)                          for d in range(n)]
    low_breach  = [_make_var(prob, f"low_breach_{d}",  lb=0)                          for d in range(n)]
    high_breach = [_make_var(prob, f"high_breach_{d}", lb=0)                          for d in range(n)]
    b_over      = [_make_var(prob, f"b_over_{d}",      lb=0, ub=1, cat="Binary")      for d in range(n)]

    # Objective: minimise unmet demand first, then operating bound breaches, overflow, and tariff-weighted pumping
    prob += (
        lambda_shortage      * pulp.lpSum(unmet)
        + lambda_bound_breach * (pulp.lpSum(low_breach) + pulp.lpSum(high_breach))
        + lambda_overflow     * pulp.lpSum(overflow)
        + lambda_pump         * pulp.lpSum(tariffs[d] * pump[d] for d in range(n))
    )

    for d in range(n):
        avail = min(supply[d], daily_pump_limit_ml)
        s_prev = starting_storage_ml if d == 0 else storage[d - 1]

        prob += pump[d]      <= avail
        prob += delivered[d] <= demand[d]
        prob += delivered[d] <= pump[d] + s_prev
        prob += unmet[d]     == demand[d] - delivered[d]

        # Enforce [20%, 95%] operating bounds softly (slack only activates if physically unavoidable)
        prob += storage[d] + low_breach[d]  >= low_ml
        prob += storage[d] - high_breach[d] <= high_ml

        # raw = s_prev + pump_d - delivered_d
        # overflow_d = max(0, raw - cap)   [big-M]
        raw = pump[d] + s_prev - delivered[d]
        prob += overflow[d] >= raw - cap
        prob += overflow[d] <= BIG_M * b_over[d]
        prob += raw - cap    <= BIG_M * b_over[d]
        prob += storage[d]  == raw - overflow[d]

    status   = _solve(prob, verbose)
    pump_v   = [_val(pump[d])      for d in range(n)]
    deliv_v  = [_val(delivered[d]) for d in range(n)]
    stor_v   = [_val(storage[d])   for d in range(n)]
    over_v   = [_val(overflow[d])  for d in range(n)]
    unmet_v  = [_val(unmet[d])     for d in range(n)]

    return {
        "status":              status,
        "optimization_target": "P90" if conservative_mode else "P50",
        "pump_ml":             pump_v,
        "delivered_ml":        deliv_v,
        "storage_ml":          stor_v,
        "storage_pct":         [100.0 * s / cap for s in stor_v],
        "overflow_ml":         over_v,
        "unmet_ml":            unmet_v,
        "total_unmet":         sum(unmet_v),
        "total_overflow":      sum(over_v),
    }


# ---------------------------------------------------------------------------
# Greedy Baseline Scheduler
# ---------------------------------------------------------------------------

def greedy_schedule(
    *,
    supply_mld: list[float] | np.ndarray,
    demand_mld: list[float] | np.ndarray,
    starting_storage_ml: float,
    storage_capacity_ml: float,
    daily_pump_limit_ml: float,
    demand_p90_mld: list[float] | np.ndarray | None = None,
    conservative_mode: bool = False,
) -> dict:
    """
    Greedy (unoptimised) baseline scheduler.

    Strategy: pump as much as possible without breaching HIGH_SP,
    then deliver as much demand as available water allows.

    Uses the CORRECTED mass-balance calculation (bug-fix vs original app.py):
        raw_storage = storage + pump - delivered   # BEFORE clamping
        overflow    = max(0, raw_storage - cap)
        storage     = clamp(raw_storage, [0, cap])

    Returns the same dict schema as run_lp_optimizer.
    """
    supply = list(supply_mld)
    if conservative_mode and demand_p90_mld is not None:
        demand = list(demand_p90_mld)
    else:
        demand = list(demand_mld)
    n       = len(supply)
    cap     = storage_capacity_ml
    high_ml = HIGH_SP * cap

    storage  = starting_storage_ml
    pump_v, deliv_v, stor_v, pct_v, over_v, unmet_v = [], [], [], [], [], []

    for d in range(n):
        avail = min(supply[d], daily_pump_limit_ml)
        pump  = min(avail, max(0.0, high_ml - storage))

        available_water = pump + storage
        delivered = min(demand[d], available_water)
        unmet     = max(0.0, demand[d] - delivered)

        # CORRECTED mass balance
        raw_storage = storage + pump - delivered
        overflow    = max(0.0, raw_storage - cap)
        storage     = max(0.0, min(cap, raw_storage))

        pump_v.append(pump)
        deliv_v.append(delivered)
        stor_v.append(storage)
        pct_v.append(100.0 * storage / cap)
        over_v.append(overflow)
        unmet_v.append(unmet)

    return {
        "status":              "Greedy",
        "optimization_target": "P90" if conservative_mode else "P50",
        "pump_ml":             pump_v,
        "delivered_ml":   deliv_v,
        "storage_ml":     stor_v,
        "storage_pct":    pct_v,
        "overflow_ml":    over_v,
        "unmet_ml":       unmet_v,
        "total_unmet":    sum(unmet_v),
        "total_overflow": sum(over_v),
    }
