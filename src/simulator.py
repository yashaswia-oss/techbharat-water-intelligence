"""
src/simulator.py — Multi-Day Mass-Balance Simulation Engine
AI-Based Water Demand, Supply & Storage Optimisation | TechBharat C2-21
Student: Bera Yashwant Pavan Kumar

Wraps optimizer outputs into tidy Pandas DataFrames for Streamlit display
and CSV download.  Accepts forecast DataFrames from either the canonical
(Date/Supply_MLD/Demand_MLD) or legacy (date/supply_mld/demand_mld) schemas.

Overflow bug fix summary
------------------------
OLD (buggy — from original app.py lines 49-50):
    storage  = min(cap, max(0, storage + release - delivered))
    overflow = max(0, storage + release - delivered - cap)
    # BUG: storage is already clamped; overflow always evaluates to 0.

FIXED:
    raw_storage = storage + pump - delivered           # BEFORE clamping
    overflow    = max(0.0, raw_storage - cap)          # genuine spill
    storage     = max(0.0, min(cap, raw_storage))      # then clamp
"""

from __future__ import annotations

import pandas as pd
import numpy as np

from src.optimizer import (
    run_lp_optimizer,
    greedy_schedule,
    LOW_SP,
    HIGH_SP,
    _PULP_AVAILABLE,
)
from src.forecaster import (
    DATE_COL,
    SUPPLY_COL,
    DEMAND_COL,
    DEMAND_P10_COL,
    DEMAND_P50_COL,
    DEMAND_P90_COL,
    _normalise_forecast_df,
)

# ---------------------------------------------------------------------------
# Output column names
# ---------------------------------------------------------------------------
OUT_COLS = [
    "Date",
    "Reservoir Supply (ML)",
    "Zone Demand (ML)",
    "Demand P10 (ML)",
    "Demand P50 (ML)",
    "Demand P90 (ML)",
    "Scheduled Pump (ML)",
    "Water Delivered (ML)",
    "Unmet Demand (ML)",
    "OHT Storage (ML)",
    "OHT Storage (%)",
    "Overflow (ML)",
]


def _extract(
    forecast_df: pd.DataFrame,
) -> tuple[list[float], list[float], list[float], list[float], np.ndarray, list[float]]:
    """Return (supply, demand_p50, demand_p10, demand_p90, dates, tariffs) from a forecast DataFrame."""
    norm = _normalise_forecast_df(forecast_df)
    if norm is None:
        raise ValueError(f"Forecast DataFrame must contain {DATE_COL}, {SUPPLY_COL}, {DEMAND_COL}.")
    supply     = norm[SUPPLY_COL].tolist()
    demand_p50 = norm[DEMAND_P50_COL].tolist()
    demand_p10 = norm[DEMAND_P10_COL].tolist()
    demand_p90 = norm[DEMAND_P90_COL].tolist()
    dates      = norm[DATE_COL].values
    # Off-peak tariff discount (0.85 on Sat/Sun, 1.00 on weekdays) to prefer off-peak windows
    tariffs = [0.85 if pd.Timestamp(dt).dayofweek >= 5 else 1.0 for dt in dates]
    return supply, demand_p50, demand_p10, demand_p90, dates, tariffs


def _result_to_df(
    result: dict,
    supply: list[float],
    demand_p50: list[float],
    demand_p10: list[float],
    demand_p90: list[float],
    dates: np.ndarray,
    conservative_mode: bool = False,
) -> pd.DataFrame:
    active_demand = demand_p90 if conservative_mode else demand_p50
    return pd.DataFrame({
        "Date":                  dates,
        "Reservoir Supply (ML)": supply,
        "Zone Demand (ML)":      active_demand,
        "Demand P10 (ML)":       demand_p10,
        "Demand P50 (ML)":       demand_p50,
        "Demand P90 (ML)":       demand_p90,
        "Scheduled Pump (ML)":   result["pump_ml"],
        "Water Delivered (ML)":  result["delivered_ml"],
        "Unmet Demand (ML)":     result["unmet_ml"],
        "OHT Storage (ML)":      result["storage_ml"],
        "OHT Storage (%)":       result["storage_pct"],
        "Overflow (ML)":         result["overflow_ml"],
    })


def _solve_lp_or_greedy(
    supply: list[float],
    demand_p50: list[float],
    demand_p90: list[float],
    tariffs: list[float],
    start_ml: float,
    storage_capacity_ml: float,
    daily_pump_limit_ml: float,
    use_optimizer: bool,
    conservative_mode: bool = False,
) -> tuple[dict, str]:
    """Run LP optimiser when enabled and Optimal, otherwise fall back to greedy baseline."""
    if use_optimizer and _PULP_AVAILABLE:
        try:
            result = run_lp_optimizer(
                supply_mld=supply,
                demand_mld=demand_p50,
                demand_p90_mld=demand_p90,
                conservative_mode=conservative_mode,
                starting_storage_ml=start_ml,
                storage_capacity_ml=storage_capacity_ml,
                daily_pump_limit_ml=daily_pump_limit_ml,
                tariff_weights=tariffs,
            )
            if result.get("status") == "Optimal":
                suffix = " (P90 Safe)" if conservative_mode else ""
                return result, f"LP Optimised{suffix}"
        except Exception:
            pass

    result = greedy_schedule(
        supply_mld=supply,
        demand_mld=demand_p50,
        demand_p90_mld=demand_p90,
        conservative_mode=conservative_mode,
        starting_storage_ml=start_ml,
        storage_capacity_ml=storage_capacity_ml,
        daily_pump_limit_ml=daily_pump_limit_ml,
    )
    suffix = " (P90 Safe)" if conservative_mode else ""
    return result, f"Greedy Baseline{suffix}"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def build_schedule_df(
    forecast_df: pd.DataFrame,
    *,
    starting_storage_pct: float,
    storage_capacity_ml: float,
    daily_pump_limit_ml: float,
    use_optimizer: bool = True,
    conservative_mode: bool = False,
) -> tuple[pd.DataFrame, str]:
    """
    Build a daily mass-balance schedule DataFrame.

    Parameters
    ----------
    forecast_df           : output of ``forecaster.get_forecast``
    starting_storage_pct  : initial OHT level (0–100 %)
    storage_capacity_ml   : total usable OHT capacity (ML)
    daily_pump_limit_ml   : maximum daily pumping volume (ML)
    use_optimizer         : use LP optimiser if PuLP available; else greedy
    conservative_mode     : optimise against P90 peak demand instead of P50

    Returns
    -------
    (schedule_df, label)
    """
    supply, demand_p50, demand_p10, demand_p90, dates, tariffs = _extract(forecast_df)
    start_ml = storage_capacity_ml * starting_storage_pct / 100.0
    result, schedule_type = _solve_lp_or_greedy(
        supply, demand_p50, demand_p90, tariffs, start_ml,
        storage_capacity_ml, daily_pump_limit_ml, use_optimizer,
        conservative_mode=conservative_mode,
    )
    df_out = _result_to_df(
        result, supply, demand_p50, demand_p10, demand_p90, dates,
        conservative_mode=conservative_mode,
    )
    return df_out, schedule_type


def compare_schedules(
    forecast_df: pd.DataFrame,
    *,
    starting_storage_pct: float,
    storage_capacity_ml: float,
    daily_pump_limit_ml: float,
    conservative_mode: bool = False,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Return both LP-optimised and greedy schedules for side-by-side comparison.

    Returns
    -------
    (opt_df, greedy_df)
    """
    supply, demand_p50, demand_p10, demand_p90, dates, tariffs = _extract(forecast_df)
    start_ml = storage_capacity_ml * starting_storage_pct / 100.0

    greedy, _ = _solve_lp_or_greedy(
        supply, demand_p50, demand_p90, tariffs, start_ml,
        storage_capacity_ml, daily_pump_limit_ml, use_optimizer=False,
        conservative_mode=conservative_mode,
    )
    greedy_df = _result_to_df(
        greedy, supply, demand_p50, demand_p10, demand_p90, dates,
        conservative_mode=conservative_mode,
    )

    opt, _ = _solve_lp_or_greedy(
        supply, demand_p50, demand_p90, tariffs, start_ml,
        storage_capacity_ml, daily_pump_limit_ml, use_optimizer=True,
        conservative_mode=conservative_mode,
    )
    opt_df = _result_to_df(
        opt, supply, demand_p50, demand_p10, demand_p90, dates,
        conservative_mode=conservative_mode,
    )

    return opt_df, greedy_df


def compute_kpis(df: pd.DataFrame, storage_capacity_ml: float) -> dict:
    """
    Compute top-level KPI metrics from a schedule DataFrame.

    Returns
    -------
    dict:
        forecast_supply   (MLD avg), forecast_demand (MLD avg),
        avg_pump (MLD avg), total_unmet (ML), coverage_pct (%),
        total_overflow (ML), min_storage_pct (%), max_storage_pct (%),
        end_storage_pct (%), low_sp_breach_days (int), high_sp_breach_days (int),
        forecast_demand_p50 (MLD avg), forecast_demand_p90 (MLD avg),
        conservative_mode (bool)
    """
    total_demand   = df["Zone Demand (ML)"].sum()
    total_unmet    = df["Unmet Demand (ML)"].sum()
    total_overflow = df["Overflow (ML)"].sum()
    coverage       = (
        100.0 * (total_demand - total_unmet) / total_demand
        if total_demand else 100.0
    )
    p50_mean = (
        float(df["Demand P50 (ML)"].mean())
        if "Demand P50 (ML)" in df.columns
        else float(df["Zone Demand (ML)"].mean())
    )
    p90_mean = (
        float(df["Demand P90 (ML)"].mean())
        if "Demand P90 (ML)" in df.columns
        else float(df["Zone Demand (ML)"].mean())
    )
    is_conservative = (
        "Demand P90 (ML)" in df.columns
        and "Demand P50 (ML)" in df.columns
        and abs(float(df["Zone Demand (ML)"].sum()) - float(df["Demand P90 (ML)"].sum())) < 1e-4
        and abs(float(df["Demand P90 (ML)"].sum()) - float(df["Demand P50 (ML)"].sum())) > 1e-4
    )

    return {
        "forecast_supply":     float(df["Reservoir Supply (ML)"].mean()),
        "forecast_demand":     float(df["Zone Demand (ML)"].mean()),
        "forecast_demand_p50": p50_mean,
        "forecast_demand_p90": p90_mean,
        "conservative_mode":   bool(is_conservative),
        "avg_pump":            float(df["Scheduled Pump (ML)"].mean()),
        "total_unmet":         float(total_unmet),
        "coverage_pct":        float(coverage),
        "total_overflow":      float(total_overflow),
        "min_storage_pct":     float(df["OHT Storage (%)"].min()),
        "max_storage_pct":     float(df["OHT Storage (%)"].max()),
        "end_storage_pct":     float(df["OHT Storage (%)"].iloc[-1]),
        "low_sp_breach_days":  int((df["OHT Storage (%)"] < LOW_SP * 100).sum()),
        "high_sp_breach_days": int((df["OHT Storage (%)"] > HIGH_SP * 100).sum()),
    }
