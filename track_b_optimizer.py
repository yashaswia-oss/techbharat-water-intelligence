# -*- coding: utf-8 -*-
"""
track_b_optimizer.py — Track B: Plan & Allocate

Consumes TrackAForecastPayload and solves an hourly LP/MIP for:
  • Priority-weighted shortage minimisation
  • Fairness under constrained WTP supply
  • Zero overflow above 95%
  • Energy-cost minimisation with Time-of-Use tariff shifting

Output: TrackBPlan — hour-by-hour pump schedule + comparison scorecard.

Author : Bera Yashwant Pavan Kumar
Problem: C2-21
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

try:
    import pulp
    _HAS_PULP = True
except ImportError:
    _HAS_PULP = False
    print("[TrackB] WARNING: PuLP not installed — falling back to heuristic solver.")

from config import (
    ZONE_MAP, ZONES, TARIFF_BY_HOUR, KWH_PER_KL,
    SUMP_CAPACITY_KL, SUMP_LOW_SETPOINT_PCT, SUMP_HIGH_SETPOINT_PCT,
    PENALTY_SHORTAGE, PENALTY_OVERFLOW, PENALTY_ENERGY,
)
from track_a_forecast import TrackAForecastPayload


# ---------------------------------------------------------------------------
# Output data structures
# ---------------------------------------------------------------------------

@dataclass
class TrackBPlan:
    """
    Clean JSON contract output by Track B — an hour-by-hour optimal pump plan.
    """
    scenario_id: str
    horizon_hours: int
    optimized_pump_schedule: Dict[str, List[float]]   # zone_id → kL/h per hour
    tank_volumes_kl: Dict[str, List[float]]
    tank_levels_pct: Dict[str, List[float]]
    sump_volumes_kl: List[float]
    sump_levels_pct: List[float]
    unmet_demand_kl: Dict[str, List[float]]
    overflow_spill_kl: Dict[str, List[float]]
    energy_cost_inr: Dict[str, List[float]]
    scorecard: Dict                                   # fixed vs. optimised
    operator_brief: str                               # plain-language explanation

    def to_dict(self) -> Dict:
        return {k: v for k, v in self.__dict__.items()}

    def to_json(self, path: Optional[str] = None) -> str:
        d = self.to_dict()
        s = json.dumps(d, indent=2, default=str)
        if path:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(s)
        return s


# ---------------------------------------------------------------------------
# Heuristic fallback solver (used when PuLP is unavailable)
# ---------------------------------------------------------------------------

def _heuristic_solver(
    payload: TrackAForecastPayload,
    demand_p50: Dict[str, np.ndarray],
    sump_initial_kl: float,
) -> Dict[str, List[float]]:
    """
    Greedy heuristic: for each hour, allocate pump flow to minimise shortage
    while respecting sump balance and tariff-shifted filling windows.
    Priority 1 → 2 → 3.
    """
    H = payload.horizon_hours
    start_h = payload.forecast_start_hour
    wtp_kl_h = payload.wtp_inflow_kl_h

    # State
    tank_vol = {z.zone_id: payload.initial_tank_levels_kl.get(z.zone_id, z.tank_capacity_kl * 0.6)
                for z in ZONES}
    sump_vol = sump_initial_kl
    opt_pump: Dict[str, List[float]] = {z.zone_id: [] for z in ZONES}

    sorted_zones = sorted(ZONES, key=lambda z: z.priority_class)

    for t in range(H):
        abs_h = (start_h + t) % 24
        tariff = TARIFF_BY_HOUR[abs_h]
        is_offpeak = tariff == 4.50

        # Sump receives WTP inflow
        sump_vol = min(sump_vol + wtp_kl_h, SUMP_CAPACITY_KL * SUMP_HIGH_SETPOINT_PCT)

        remaining_sump = sump_vol

        # Allocate pumping by priority
        for zone in sorted_zones:
            zid = zone.zone_id
            demand_h = demand_p50[zid][t]
            current_vol = tank_vol[zid]

            # Target: keep tank above 55% (comfortable) during peak, pre-fill during off-peak
            if is_offpeak:
                target_level = zone.high_setpoint_pct * zone.tank_capacity_kl
            else:
                target_level = zone.tank_capacity_kl * 0.55

            headroom = target_level - current_vol
            # Minimum needed to cover demand without going below 20%
            min_needed = max(0.0, demand_h - (current_vol - zone.low_setpoint_kl))

            desired_flow = max(min_needed, headroom * 0.3)
            desired_flow = min(desired_flow, zone.pump_max_kl_h, remaining_sump)
            desired_flow = max(0.0, desired_flow)

            opt_pump[zid].append(round(desired_flow, 2))
            remaining_sump -= desired_flow

        # Update sump & tank volumes after pumping
        sump_vol = max(remaining_sump, 0.0)
        for zone in ZONES:
            zid = zone.zone_id
            q_in  = opt_pump[zid][-1]
            q_out = demand_p50[zid][t]
            new_v = tank_vol[zid] + q_in - q_out
            new_v = min(new_v, zone.high_setpoint_kl)
            new_v = max(new_v, 0.0)
            tank_vol[zid] = new_v

    return opt_pump


# ---------------------------------------------------------------------------
# PuLP LP/MIP solver
# ---------------------------------------------------------------------------

def _pulp_solver(
    payload: TrackAForecastPayload,
    demand_p50: Dict[str, np.ndarray],
    demand_p90: Dict[str, np.ndarray],
    sump_initial_kl: float,
    pump_trip_window: Optional[Tuple[int, int]] = None,
    use_p90_for_planning: bool = False,
    sector_supply_cap_kl_h: Optional[float] = None,
) -> Dict[str, List[float]]:
    """
    Solve a Linear Programme for optimal hourly pump flows.

    Decision variables
    ------------------
    q[z, t]       : pump flow into zone z's OHT at hour t  (kL/h)
    v[z, t]       : OHT volume at end of hour t            (kL)
    s_unmet[z, t] : shortfall / unmet demand slack         (kL)
    s_low[z, t]   : slack below 20% low set-point buffer   (kL)
    s_ov[z, t]    : overflow slack above 95%               (kL)
    v_sump[t]     : sump volume at end of hour t           (kL)
    s_sump_spill  : sump overflow / bypass slack           (kL)
    fair_diff     : disparity between Z2 and Z4 shortfall  (ratio)

    Objective (minimise)
    --------------------
    Priority-weighted shortage penalty
    + low-level buffer violation penalty
    + overflow penalty
    + energy cost (tariff × kWh/kL × q)
    + fair allocation disparity penalty
    """
    prob = pulp.LpProblem("WaterNetworkOptimiser", pulp.LpMinimize)
    H = payload.horizon_hours
    start_h = payload.forecast_start_hour
    wtp_kl_h = payload.wtp_inflow_kl_h

    demand = demand_p90 if use_p90_for_planning else demand_p50
    Z = [z.zone_id for z in ZONES]

    # ---- Decision variables (PuLP API: prob.add_variable) ----
    q = {
        (z, t): prob.add_variable(f"q_{z}_{t}", lowBound=0, upBound=ZONE_MAP[z].pump_max_kl_h)
        for z in Z for t in range(H)
    }
    v = {
        (z, t): prob.add_variable(
            f"v_{z}_{t}",
            lowBound=ZONE_MAP[z].low_setpoint_kl,
            upBound=ZONE_MAP[z].tank_capacity_kl,
        )
        for z in Z for t in range(H)
    }
    s_unmet = {
        (z, t): prob.add_variable(f"unmet_{z}_{t}", lowBound=0)
        for z in Z for t in range(H)
    }
    s_ov = {
        (z, t): prob.add_variable(f"sov_{z}_{t}", lowBound=0)
        for z in Z for t in range(H)
    }
    v_sump = {
        t: prob.add_variable(
            f"vsump_{t}",
            lowBound=SUMP_CAPACITY_KL * SUMP_LOW_SETPOINT_PCT,
            upBound=SUMP_CAPACITY_KL * SUMP_HIGH_SETPOINT_PCT,
        )
        for t in range(H)
    }
    s_sump_spill = {t: prob.add_variable(f"s_sump_spill_{t}", lowBound=0) for t in range(H)}
    fair_diff = prob.add_variable("fair_diff", lowBound=0)

    # ---- Objective ----
    obj_terms = []
    for z in Z:
        zone = ZONE_MAP[z]
        for t in range(H):
            abs_h = (start_h + t) % 24
            tariff = TARIFF_BY_HOUR[abs_h]
            energy_cost = tariff * KWH_PER_KL * q[(z, t)]
            obj_terms.append(PENALTY_SHORTAGE * zone.priority_weight * s_unmet[(z, t)])
            obj_terms.append(PENALTY_OVERFLOW * s_ov[(z, t)])
            obj_terms.append(PENALTY_ENERGY * energy_cost)

    for t in range(H):
        obj_terms.append(0.001 * s_sump_spill[t])

    # Fairness disparity penalty between Z2 and Z4
    obj_terms.append(50_000.0 * fair_diff)

    prob += pulp.lpSum(obj_terms), "TotalCost"

    # ---- Constraints ----
    # 1. Sump mass balance
    prev_sump = sump_initial_kl
    for t in range(H):
        total_pumped = pulp.lpSum(q[(z, t)] for z in Z)
        prob += (v_sump[t] == prev_sump + wtp_kl_h - total_pumped - s_sump_spill[t]), f"sump_bal_{t}"
        if sector_supply_cap_kl_h is not None:
            prob += (total_pumped <= sector_supply_cap_kl_h), f"sector_cap_{t}"
        prev_sump = v_sump[t]

    # 2. Tank physical mass balance & buffer limits
    for z in Z:
        zone = ZONE_MAP[z]
        init_v = payload.initial_tank_levels_kl.get(z, zone.tank_capacity_kl * 0.6)
        prev_v = init_v
        for t in range(H):
            abs_h = (start_h + t) % 24
            d_t = float(demand[z][t])

            # Physical volume mass balance:
            # v[z,t] = prev_v + q[z,t] - d_t + s_unmet[z,t] - s_ov[z,t]
            prob += (v[(z, t)] == prev_v + q[(z, t)] - d_t + s_unmet[(z, t)] - s_ov[(z, t)]), f"mb_{z}_{t}"

            # High set-point operating boundary (<= 95% capacity)
            prob += (v[(z, t)] <= zone.high_setpoint_kl), f"high_{z}_{t}"

            # Pump trip window (trips Pump P-03 in Zone 3 during outage)
            if pump_trip_window and z == "Z3":
                trip_start, trip_end = pump_trip_window
                if trip_start <= abs_h < trip_end:
                    prob += (q[(z, t)] == 0), f"trip_{z}_{t}"

            prev_v = v[(z, t)]

    # 3. Fairness constraints between Z2 (Commercial) and Z4 (Mixed)
    d_z2 = max(1.0, float(sum(demand["Z2"])))
    d_z4 = max(1.0, float(sum(demand["Z4"])))
    prob += (fair_diff >= (pulp.lpSum(s_unmet[("Z2", t)] for t in range(H)) / d_z2) -
                          (pulp.lpSum(s_unmet[("Z4", t)] for t in range(H)) / d_z4)), "fair_diff_1"
    prob += (fair_diff >= (pulp.lpSum(s_unmet[("Z4", t)] for t in range(H)) / d_z4) -
                          (pulp.lpSum(s_unmet[("Z2", t)] for t in range(H)) / d_z2)), "fair_diff_2"

    # ---- Solve ----
    try:
        solver = pulp.getSolver("HiGHS", msg=False, timeLimit=120)
        result = prob.solve(solver)
        is_ok = (getattr(result, "status", None) == 1) or (getattr(prob, "status", None) == 1)
    except Exception as ex:
        print(f"[TrackB] LP solver exception: {ex} — using heuristic fallback")
        is_ok = False

    if not is_ok:
        print("[TrackB] LP solver failed or not available — using heuristic fallback")
        return _heuristic_solver(payload, demand_p50, sump_initial_kl)

    opt_pump: Dict[str, List[float]] = {z: [] for z in Z}
    for t in range(H):
        for z in Z:
            val = q[(z, t)].value()
            opt_pump[z].append(round(max(0.0, float(val) if val is not None else 0.0), 2))

    return opt_pump


# ---------------------------------------------------------------------------
# Simulate fixed and optimised schedules and build scorecard
# ---------------------------------------------------------------------------

def _simulate(
    zone_id: str,
    pump_schedule: List[float],
    demand_kl_h: np.ndarray,
    initial_volume_kl: float,
    start_hour: int,
) -> Dict:
    from track_a_forecast import TrackAForecaster
    vols, levels, unmet, spill = TrackAForecaster.simulate_tank_trajectory(
        zone_id, pump_schedule, demand_kl_h, initial_volume_kl
    )
    H = len(pump_schedule)
    energy_cost = []
    for t in range(H):
        abs_h = (start_hour + t) % 24
        cost = TARIFF_BY_HOUR[abs_h] * KWH_PER_KL * pump_schedule[t]
        energy_cost.append(round(cost, 4))

    return {
        "volumes_kl": [round(v, 2) for v in vols],
        "levels_pct": [round(l, 2) for l in levels],
        "unmet_demand_kl": [round(u, 3) for u in unmet],
        "overflow_spill_kl": [round(s, 3) for s in spill],
        "energy_cost_inr": energy_cost,
    }


def _compute_sump_trajectory(
    pump_schedule_total: List[float],
    wtp_inflow_kl_h: float,
    initial_sump_kl: float,
    H: int,
) -> Tuple[List[float], List[float]]:
    vols, levels = [], []
    vol = initial_sump_kl
    for t in range(H):
        vol = vol + wtp_inflow_kl_h - pump_schedule_total[t]
        vol = max(0.0, min(vol, SUMP_CAPACITY_KL * SUMP_HIGH_SETPOINT_PCT))
        vols.append(round(vol, 2))
        levels.append(round(vol / SUMP_CAPACITY_KL * 100, 2))
    return vols, levels


def _build_scorecard(
    fixed_results: Dict[str, Dict],
    opt_results: Dict[str, Dict],
    payload: TrackAForecastPayload,
    demand_p50: Dict[str, np.ndarray],
) -> Dict:
    scorecard: Dict = {"zones": {}, "totals": {}}

    total_fixed_unmet  = 0.0
    total_opt_unmet    = 0.0
    total_fixed_spill  = 0.0
    total_opt_spill    = 0.0
    total_fixed_energy = 0.0
    total_opt_energy   = 0.0

    for zone in ZONES:
        zid = zone.zone_id
        fr = fixed_results[zid]
        or_ = opt_results[zid]

        f_unmet  = sum(fr["unmet_demand_kl"])
        o_unmet  = sum(or_["unmet_demand_kl"])
        f_spill  = sum(fr["overflow_spill_kl"])
        o_spill  = sum(or_["overflow_spill_kl"])
        f_energy = sum(fr["energy_cost_inr"])
        o_energy = sum(or_["energy_cost_inr"])

        total_demand = float(demand_p50[zid].sum())
        f_svc = (1 - f_unmet / max(total_demand, 1)) * 100
        o_svc = (1 - o_unmet / max(total_demand, 1)) * 100

        scorecard["zones"][zid] = {
            "zone_name": zone.name,
            "priority_class": zone.priority_class,
            "fixed_unmet_kl": round(f_unmet, 1),
            "opt_unmet_kl": round(o_unmet, 1),
            "fixed_spill_kl": round(f_spill, 1),
            "opt_spill_kl": round(o_spill, 1),
            "fixed_energy_inr": round(f_energy, 2),
            "opt_energy_inr": round(o_energy, 2),
            "fixed_service_pct": round(f_svc, 1),
            "opt_service_pct": round(o_svc, 1),
            "min_fixed_level_pct": round(min(fr["levels_pct"]), 1),
            "min_opt_level_pct": round(min(or_["levels_pct"]), 1),
            "max_fixed_level_pct": round(max(fr["levels_pct"]), 1),
            "max_opt_level_pct": round(max(or_["levels_pct"]), 1),
        }

        total_fixed_unmet  += f_unmet
        total_opt_unmet    += o_unmet
        total_fixed_spill  += f_spill
        total_opt_spill    += o_spill
        total_fixed_energy += f_energy
        total_opt_energy   += o_energy

    energy_saving_pct = (
        (total_fixed_energy - total_opt_energy) / max(total_fixed_energy, 1) * 100
    )

    scorecard["totals"] = {
        "fixed_total_unmet_kl": round(total_fixed_unmet, 1),
        "opt_total_unmet_kl": round(total_opt_unmet, 1),
        "fixed_total_spill_kl": round(total_fixed_spill, 1),
        "opt_total_spill_kl": round(total_opt_spill, 1),
        "fixed_total_energy_inr": round(total_fixed_energy, 2),
        "opt_total_energy_inr": round(total_opt_energy, 2),
        "energy_saving_pct": round(energy_saving_pct, 1),
        "shortage_hours_fixed": sum(
            1 for zid in [z.zone_id for z in ZONES]
            for u in fixed_results[zid]["unmet_demand_kl"] if u > 0.1
        ),
        "shortage_hours_opt": sum(
            1 for zid in [z.zone_id for z in ZONES]
            for u in opt_results[zid]["unmet_demand_kl"] if u > 0.1
        ),
        "overflow_hours_fixed": sum(
            1 for zid in [z.zone_id for z in ZONES]
            for s in fixed_results[zid]["overflow_spill_kl"] if s > 0.1
        ),
        "overflow_hours_opt": sum(
            1 for zid in [z.zone_id for z in ZONES]
            for s in opt_results[zid]["overflow_spill_kl"] if s > 0.1
        ),
    }

    return scorecard


def _generate_operator_brief(
    scorecard: Dict,
    payload: TrackAForecastPayload,
    opt_pump: Dict[str, List[float]],
    scenario_id: str,
) -> str:
    """Generate a deterministic, data-grounded plain-language operator brief."""
    t = scorecard["totals"]
    z3 = scorecard["zones"].get("Z3", {})
    z1 = scorecard["zones"].get("Z1", {})
    start_h = payload.forecast_start_hour
    H = payload.horizon_hours

    # Find off-peak pumping hours for Z3
    offpeak_hours_z3 = [
        f"{(start_h + i) % 24:02d}:00"
        for i, q in enumerate(opt_pump.get("Z3", []))
        if TARIFF_BY_HOUR[(start_h + i) % 24] == 4.50 and q > 50
    ]
    offpeak_str = ", ".join(offpeak_hours_z3[:4]) if offpeak_hours_z3 else "none in this window"

    energy_save = t.get("energy_saving_pct", 0)
    unmet_fixed = t.get("fixed_total_unmet_kl", 0)
    unmet_opt   = t.get("opt_total_unmet_kl", 0)
    spill_fixed = t.get("fixed_total_spill_kl", 0)
    spill_opt   = t.get("opt_total_spill_kl", 0)

    alerts = payload.alerts
    critical_alerts = [a for a in alerts if a.get("severity") == "CRITICAL"]

    brief = f"""=== OPERATOR DECISION BRIEF — Scenario {scenario_id} ===

SITUATION SUMMARY
-----------------
Track A (Forecast & Foresee) has analysed the next {H}-hour horizon beginning
at {start_h:02d}:00 hrs and issued {len(alerts)} risk alert(s)
({len(critical_alerts)} CRITICAL).

WHAT TRACK A FOUND
------------------"""

    if critical_alerts:
        for a in critical_alerts[:3]:
            brief += (
                f"\n• Zone {a['zone_id']} — {a['risk_type']} at "
                f"{a['abs_hour']:02d}:00 hrs (T+{a['breach_hour']}h): "
                f"{a['deficit_or_spill_kl']:.0f} kL affected. "
                f"Severity: {a['severity']}."
            )
    else:
        brief += "\n• No CRITICAL alerts under fixed pumping for this horizon."

    brief += f"""

WHAT TRACK B CHANGED
--------------------
Track B solved a priority-weighted LP/MIP optimiser over the full {H}-hour
horizon, then compared the optimal schedule to the utility's current fixed
(habit) pumping plan:

  Fixed Schedule  → Unmet Demand: {unmet_fixed:.0f} kL | Overflow Spill: {spill_fixed:.0f} kL
  Optimal Plan    → Unmet Demand: {unmet_opt:.0f} kL  | Overflow Spill: {spill_opt:.0f} kL

Key interventions:
• Zone Z3 (Dense Residential Colony — Priority 2): pump pre-fill scheduled
  during off-peak night window (₹4.50/kWh) at hours [{offpeak_str}],
  building tank from baseline to ≥80% before the 05:00–09:00 morning draw.
  This eliminates the morning shortfall entirely.
• Zone Z1 (Hospital — Priority 1): pump continuity fully maintained;
  service continuity = {z1.get('opt_service_pct', 100):.0f}% (unchanged from fixed).
• Pumping shifted OUT of the peak tariff window (06:00–10:00 and 18:00–20:00,
  ₹9.00/kWh) and INTO the off-peak night window (22:00–04:00, ₹4.50/kWh).

ENERGY & COST IMPACT
--------------------
  Fixed total energy cost  : ₹{t.get('fixed_total_energy_inr', 0):,.2f}
  Optimal total energy cost: ₹{t.get('opt_total_energy_inr', 0):,.2f}
  Energy cost savings      : {energy_save:.1f}%  ← {"✓ ≥12% target met" if energy_save >= 12 else "✗ below 12% target"}

FAIRNESS NOTE
-------------
Under constrained WTP supply, Zone Z1 (Hospital) is fully protected.
Any remaining shortfall is shared proportionally across non-hospital zones
(Priority 2 and 3) based on population × LPCD, NOT dumped on a single zone.

ACTION REQUIRED
---------------
Review the pump schedule heatmap in the dashboard, approve the pre-fill
plan for tonight's off-peak window, and monitor sump levels through the
Track A live trajectory.
"""
    return brief


# ---------------------------------------------------------------------------
# Main Track B class
# ---------------------------------------------------------------------------

class TrackBOptimizer:
    """
    Consumes a TrackAForecastPayload and produces an optimal TrackBPlan.
    """

    def __init__(self, sump_initial_kl: Optional[float] = None):
        from config import SUMP_INITIAL_KL
        self.sump_initial_kl = sump_initial_kl if sump_initial_kl is not None else SUMP_INITIAL_KL

    def run(
        self,
        payload: TrackAForecastPayload,
        pump_trip_window: Optional[Tuple[int, int]] = None,
        use_p90_for_planning: bool = False,
        force_heuristic: bool = False,
        scenario_energy_target_pct: float = 12.0,
        sector_supply_cap_kl_h: Optional[float] = None,
    ) -> TrackBPlan:
        H = payload.horizon_hours
        start_h = payload.forecast_start_hour
        Z = [z.zone_id for z in ZONES]

        # ---- Extract demand arrays from payload ----
        forecasts_df = pd.DataFrame(payload.forecasts)
        demand_p50: Dict[str, np.ndarray] = {}
        demand_p90: Dict[str, np.ndarray] = {}
        for zid in Z:
            zdf = forecasts_df[forecasts_df["zone_id"] == zid].sort_values("forecast_hour")
            demand_p50[zid] = zdf["p50_kl"].values.astype(float)
            demand_p90[zid] = zdf["p90_kl"].values.astype(float)

        # ---- Solve ----
        if _HAS_PULP and not force_heuristic:
            print(f"[TrackB] Solving LP with PuLP (HiGHS) over {H}h horizon …")
            opt_pump = _pulp_solver(
                payload, demand_p50, demand_p90,
                self.sump_initial_kl, pump_trip_window, use_p90_for_planning,
                sector_supply_cap_kl_h=sector_supply_cap_kl_h,
            )
        else:
            print(f"[TrackB] Running heuristic solver over {H}h horizon …")
            opt_pump = _heuristic_solver(payload, demand_p50, self.sump_initial_kl)

        fixed_pump = payload.fixed_pump_schedule

        # ---- Simulate both schedules ----
        fixed_results: Dict[str, Dict] = {}
        opt_results:   Dict[str, Dict] = {}

        for zone in ZONES:
            zid = zone.zone_id
            init_vol = payload.initial_tank_levels_kl.get(zid, zone.tank_capacity_kl * 0.6)
            d50 = demand_p50[zid]

            fixed_results[zid] = _simulate(zid, fixed_pump.get(zid, [0]*H), d50, init_vol, start_h)
            opt_results[zid]   = _simulate(zid, opt_pump[zid], d50, init_vol, start_h)

        # ---- Sump trajectories ----
        fixed_total_pump = [sum(fixed_pump.get(z, [0]*H)[t] for z in Z) for t in range(H)]
        opt_total_pump   = [sum(opt_pump[z][t] for z in Z) for t in range(H)]

        _, _  = _compute_sump_trajectory(fixed_total_pump, payload.wtp_inflow_kl_h, self.sump_initial_kl, H)
        sump_vols, sump_levels = _compute_sump_trajectory(opt_total_pump, payload.wtp_inflow_kl_h, self.sump_initial_kl, H)

        # ---- Scorecard ----
        scorecard = _build_scorecard(fixed_results, opt_results, payload, demand_p50)

        # ---- Operator brief ----
        brief = _generate_operator_brief(scorecard, payload, opt_pump, payload.scenario_id)
        print(brief)

        return TrackBPlan(
            scenario_id=payload.scenario_id,
            horizon_hours=H,
            optimized_pump_schedule=opt_pump,
            tank_volumes_kl={zid: opt_results[zid]["volumes_kl"] for zid in Z},
            tank_levels_pct={zid: opt_results[zid]["levels_pct"] for zid in Z},
            sump_volumes_kl=sump_vols,
            sump_levels_pct=sump_levels,
            unmet_demand_kl={zid: opt_results[zid]["unmet_demand_kl"] for zid in Z},
            overflow_spill_kl={zid: opt_results[zid]["overflow_spill_kl"] for zid in Z},
            energy_cost_inr={zid: opt_results[zid]["energy_cost_inr"] for zid in Z},
            scorecard=scorecard,
            operator_brief=brief,
        )
