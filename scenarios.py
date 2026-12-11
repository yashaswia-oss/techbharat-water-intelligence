"""
scenarios.py — Five pre-configured scenario definitions.

Each scenario returns a ScenarioDef dataclass that the CLI and Streamlit
app can pass directly to TrackAForecaster.run_forecast() and TrackBOptimizer.run().

Author : Bera Yashwant Pavan Kumar
Problem: C2-21
"""

from __future__ import annotations

import numpy as np
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from config import (
    ZONE_MAP, ZONES, SUMP_INITIAL_KL,
    WTP_NORMAL_KL_H, WTP_DROUGHT_KL_H,
    FORECAST_HORIZON_H,
)


# ---------------------------------------------------------------------------
# Shared helper — build a 24/72-h list of forecast-row dicts
# ---------------------------------------------------------------------------

def _make_forecast_rows(
    start_hour: int,
    horizon: int,
    base_temp: float = 36.0,
    base_humid: float = 55.0,
    rain: float = 0.0,
    is_holiday: int = 0,
    month: int = 5,
    season: str = "spring",
) -> List[Dict]:
    rows = []
    for t in range(horizon):
        h = (start_hour + t) % 24
        dow = 0  # Monday baseline
        temp_h = base_temp + 4 * np.sin(np.pi * (h - 6) / 12)
        humid_h = base_humid + 5 * np.cos(np.pi * h / 12)
        hi = temp_h + 0.5 * max(0, humid_h - 40)
        rows.append({
            "hour": h,
            "day_of_week": dow,
            "is_holiday": is_holiday,
            "event_flag": 0,
            "month": month,
            "season": season,
            "temperature_c": round(float(temp_h), 2),
            "rainfall_mm": round(float(rain), 2),
            "humidity_pct": round(float(np.clip(humid_h, 20, 100)), 2),
            "heat_index": round(float(hi), 2),
            "supply_window_flag": 1,
        })
    return rows


# ---------------------------------------------------------------------------
# ScenarioDef
# ---------------------------------------------------------------------------

@dataclass
class ScenarioDef:
    scenario_id: str
    title: str
    description: str
    horizon_hours: int
    start_hour: int
    wtp_inflow_kl_h: float
    initial_tank_levels_kl: Dict[str, float]
    forecast_rows: List[Dict]
    weather_overrides: Optional[Dict[str, Dict]]
    pump_trip_window: Optional[Tuple[int, int]]
    use_p90_for_planning: bool
    expected_zone3_shortfall_kl: float = 0.0   # for Scenario 1 assertion
    expected_energy_saving_pct: float = 12.0   # minimum target
    sector_supply_cap_kl_h: Optional[float] = None


# ---------------------------------------------------------------------------
# Scenario 1 — Headline Demo (Zone 3 morning heatwave surge)
# ---------------------------------------------------------------------------

def scenario_1_headline() -> ScenarioDef:
    """
    Heatwave causes Zone 3 demand surge (+20%).
    Fixed pumping leaves Zone 3 short by 180 kL at 07:00 AM.
    Track B eliminates shortfall by pre-filling overnight (22:00–04:00)
    with ≥12% energy savings.
    """
    start_h  = 11   # forecast starts at 11:00 (yesterday evening run)
    horizon  = 24
    rows = _make_forecast_rows(start_h, horizon, base_temp=38.0, base_humid=50.0)

    # Zone 3 heatwave: +20% demand via weather override
    # We inject a high temperature to push ML prediction up
    z3_override = {
        "temperature_c": 42.0,
        "heat_index": 46.0,
        "humidity_pct": 55.0,
    }

    # Initial tank levels — start of planning window (11:00)
    # Zone 3 starts at 55% — just about OK; will drop below 20% at 07:00
    init_levels = {
        "Z1": 1_200 * 0.70,   # 840 kL (70%)
        "Z2": 1_500 * 0.60,   # 900 kL (60%)
        "Z3": 1_500 * 0.55,   # 825 kL (55%)
        "Z4": 1_200 * 0.65,   # 780 kL (65%)
    }

    return ScenarioDef(
        scenario_id="S1",
        title="Headline Demo — Zone 3 Morning Heatwave Surge",
        description=(
            "Heatwave (+20% demand surge in Zone 3 Dense Residential Colony) causes "
            "the utility's fixed pumping schedule to leave Zone 3 short by 180 kL "
            "at 07:00 AM. Track A flags this 20h in advance. Track B pre-fills Zone 3 "
            "during 22:00–04:00 off-peak window, eliminating the 180 kL shortfall "
            "with ≥12% energy cost reduction."
        ),
        horizon_hours=horizon,
        start_hour=start_h,
        wtp_inflow_kl_h=WTP_NORMAL_KL_H,
        initial_tank_levels_kl=init_levels,
        forecast_rows=rows,
        weather_overrides={"Z3": z3_override},
        pump_trip_window=None,
        use_p90_for_planning=False,
        expected_zone3_shortfall_kl=180.0,
        expected_energy_saving_pct=12.0,
    )


# ---------------------------------------------------------------------------
# Scenario 2 — Commercial Zone Night Overflow (03:00 AM)
# ---------------------------------------------------------------------------

def scenario_2_overflow() -> ScenarioDef:
    """
    Zone 2 (Commercial) has very low night draw (~20 kL/h).
    Fixed pumping runs P-02 until 04:00 AM → tank overflows at 03:00 AM.
    Track B cuts P-02 early to prevent spill.
    """
    start_h = 20   # forecast starts at 20:00
    horizon = 24
    rows = _make_forecast_rows(start_h, horizon, base_temp=32.0, base_humid=60.0)

    # Zone 2 night-time demand is very low
    z2_override = {
        "temperature_c": 26.0,   # cool night
        "heat_index": 25.0,
    }

    init_levels = {
        "Z1": 1_200 * 0.65,
        "Z2": 1_500 * 0.88,   # 1320 kL (88%) — will overflow past 95% (1425 kL) under fixed night pumping
        "Z3": 1_500 * 0.60,
        "Z4": 1_200 * 0.60,
    }

    return ScenarioDef(
        scenario_id="S2",
        title="Commercial Zone Night Overflow — 03:00 AM Prevention",
        description=(
            "Zone 2 (Commercial & IT Hub) experiences very low night draw (~20 kL/h). "
            "Fixed pumping of P-02 continues through 04:00 AM, pushing the tank beyond "
            "95% at 03:00 AM. Track A projects the overflow breach; Track B cuts P-02 "
            "early, achieving zero overflow."
        ),
        horizon_hours=horizon,
        start_hour=start_h,
        wtp_inflow_kl_h=WTP_NORMAL_KL_H,
        initial_tank_levels_kl=init_levels,
        forecast_rows=rows,
        weather_overrides={"Z2": z2_override},
        pump_trip_window=None,
        use_p90_for_planning=False,
        expected_zone3_shortfall_kl=0.0,
        expected_energy_saving_pct=5.0,
    )


# ---------------------------------------------------------------------------
# Scenario 3 — Morning Peak Pump Trip (08:00 AM P-03 Trip)
# ---------------------------------------------------------------------------

def scenario_3_pump_trip() -> ScenarioDef:
    """
    Pump P-03 trips offline from 08:00 to 10:00 AM during morning peak.
    Fixed ops: tank drops to 12%.
    Track B: pre-buffers Z3 to 92% before 08:00; resumes after restoration.
    """
    start_h = 2    # pre-dawn planning run
    horizon = 24
    rows = _make_forecast_rows(start_h, horizon, base_temp=35.0, base_humid=50.0)

    init_levels = {
        "Z1": 1_200 * 0.68,
        "Z2": 1_500 * 0.55,
        "Z3": 1_500 * 0.50,   # starts at 50% — will drop to 12% under trip
        "Z4": 1_200 * 0.62,
    }

    return ScenarioDef(
        scenario_id="S3",
        title="Morning Peak Pump Trip — P-03 08:00 AM Trip & Recovery",
        description=(
            "Pump P-03 trips offline at 08:00–10:00 AM during the Zone 3 morning peak. "
            "Under fixed operations the tank drops to ~12% (below 20% low set-point). "
            "Track B pre-buffers the tank to ~92% before 08:00 AM using overnight pumping, "
            "and schedules top-up after the pump is restored, keeping levels ≥20%."
        ),
        horizon_hours=horizon,
        start_hour=start_h,
        wtp_inflow_kl_h=WTP_NORMAL_KL_H,
        initial_tank_levels_kl=init_levels,
        forecast_rows=rows,
        weather_overrides=None,
        pump_trip_window=(8, 10),    # P-03 (Z3) trips 08:00–09:59
        use_p90_for_planning=False,
        expected_zone3_shortfall_kl=0.0,
        expected_energy_saving_pct=8.0,
    )


# ---------------------------------------------------------------------------
# Scenario 4 — Constrained Supply & Fair Allocation (WTP −30%)
# ---------------------------------------------------------------------------

def scenario_4_constrained() -> ScenarioDef:
    """
    Raw-water shortage drops WTP from 42 MLD to 29.4 MLD.
    Track B: protects Z1 (Hospital) 100%, prioritises Z3 morning windows,
    shares deficit fairly across Z2/Z4.
    """
    start_h = 0
    horizon = 24
    rows = _make_forecast_rows(start_h, horizon, base_temp=37.0, base_humid=48.0)

    init_levels = {
        "Z1": 1_200 * 0.65,
        "Z2": 1_500 * 0.55,
        "Z3": 1_500 * 0.52,
        "Z4": 1_200 * 0.58,
    }

    return ScenarioDef(
        scenario_id="S4",
        title="Constrained Supply — WTP Output Cut 30% (42 → 29.4 MLD)",
        description=(
            "Raw water shortage drops WTP output from 42 MLD to 29.4 MLD. "
            "Track B protects Zone 1 (Hospital) at 100% fulfillment, prioritises "
            "Zone 3 (Dense Colony) morning windows, and distributes the remaining "
            "deficit fairly across Zones 2 and 4 — with a transparent allocation table."
        ),
        horizon_hours=horizon,
        start_hour=start_h,
        wtp_inflow_kl_h=WTP_DROUGHT_KL_H,   # 29.4 MLD
        initial_tank_levels_kl=init_levels,
        forecast_rows=rows,
        weather_overrides=None,
        pump_trip_window=None,
        use_p90_for_planning=False,
        expected_zone3_shortfall_kl=0.0,
        expected_energy_saving_pct=0.0,   # constrained — focus is fairness
        sector_supply_cap_kl_h=370.0,     # 30% reduction on 4-zone sector (~529 kL/h normal -> 370 kL/h)
    )


# ---------------------------------------------------------------------------
# Scenario 5 — 72-Hour Summer & Festival Outlook
# ---------------------------------------------------------------------------

def scenario_5_72h_outlook() -> ScenarioDef:
    """
    72-hour horizon: summer demand growth + Sunday/festival shifted peak.
    Multi-day sump-to-OHT balancing demonstration.
    """
    start_h = 0
    horizon = 72
    rows = _make_forecast_rows(
        start_h, horizon,
        base_temp=39.0, base_humid=50.0,
        is_holiday=1, month=5, season="spring",
    )

    init_levels = {
        "Z1": 1_200 * 0.70,
        "Z2": 1_500 * 0.60,
        "Z3": 1_500 * 0.60,
        "Z4": 1_200 * 0.65,
    }

    return ScenarioDef(
        scenario_id="S5",
        title="72-Hour Summer & Festival Outlook — Multi-Day Continuity",
        description=(
            "A 72-hour horizon combining summer demand growth and a Sunday/festival "
            "shifted peak pattern. Demonstrates multi-day sump-to-OHT balancing, "
            "pre-positioning tank levels ahead of festival day, and sustained "
            "off-peak energy cost savings."
        ),
        horizon_hours=horizon,
        start_hour=start_h,
        wtp_inflow_kl_h=WTP_NORMAL_KL_H,
        initial_tank_levels_kl=init_levels,
        forecast_rows=rows,
        weather_overrides=None,
        pump_trip_window=None,
        use_p90_for_planning=False,
        expected_zone3_shortfall_kl=0.0,
        expected_energy_saving_pct=12.0,
    )


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

ALL_SCENARIOS = [
    scenario_1_headline,
    scenario_2_overflow,
    scenario_3_pump_trip,
    scenario_4_constrained,
    scenario_5_72h_outlook,
]

SCENARIO_REGISTRY = {f"S{i+1}": fn for i, fn in enumerate(ALL_SCENARIOS)}


def get_scenario(scenario_id: str) -> ScenarioDef:
    """Return a ScenarioDef by ID ('S1'…'S5')."""
    fn = SCENARIO_REGISTRY.get(scenario_id.upper())
    if fn is None:
        raise ValueError(f"Unknown scenario '{scenario_id}'. Choose from {list(SCENARIO_REGISTRY.keys())}.")
    return fn()
