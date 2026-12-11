"""
config.py — System-wide constants for the AI Water Demand, Supply & Storage
Optimization PoC (Phase 2, Track A + Track B Pairing).

Author : Bera Yashwant Pavan Kumar
Problem: C2-21  —  AI-Based Water Demand, Supply & Storage Optimization
"""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Dict, List

# ---------------------------------------------------------------------------
# WTP & Clear-Water Sump
# ---------------------------------------------------------------------------
WTP_NORMAL_MLD: float = 42.0           # Mega-litres / day  (normal)
WTP_DROUGHT_MLD: float = 29.4          # 30 % cutback
MLD_TO_KL_PER_HOUR: float = 1_000 / 24  # 1 MLD = 1000 kL/day ÷ 24 h

WTP_NORMAL_KL_H: float = WTP_NORMAL_MLD * MLD_TO_KL_PER_HOUR   # 1750 kL/h
WTP_DROUGHT_KL_H: float = WTP_DROUGHT_MLD * MLD_TO_KL_PER_HOUR # 1225 kL/h

SUMP_CAPACITY_KL: float = 15_000.0
SUMP_INITIAL_LEVEL_PCT: float = 0.65   # 65 %
SUMP_LOW_SETPOINT_PCT: float = 0.20    # 3 000 kL
SUMP_HIGH_SETPOINT_PCT: float = 0.95   # 14 250 kL

SUMP_INITIAL_KL: float = SUMP_CAPACITY_KL * SUMP_INITIAL_LEVEL_PCT  # 9 750 kL

# ---------------------------------------------------------------------------
# Zone definitions
# ---------------------------------------------------------------------------
@dataclass
class ZoneConfig:
    zone_id: str
    name: str
    zone_type: str
    priority_class: int        # 1 = highest
    population: int
    lpcd: float                # litres per capita per day
    tank_capacity_kl: float
    pump_max_kl_h: float
    pump_id: str
    baseline_demand_kl_day: float = field(init=False)
    low_setpoint_pct: float = 0.20
    high_setpoint_pct: float = 0.95

    def __post_init__(self):
        self.baseline_demand_kl_day = self.population * self.lpcd / 1_000

    @property
    def low_setpoint_kl(self) -> float:
        return self.tank_capacity_kl * self.low_setpoint_pct

    @property
    def high_setpoint_kl(self) -> float:
        return self.tank_capacity_kl * self.high_setpoint_pct

    @property
    def baseline_demand_kl_h(self) -> float:
        return self.baseline_demand_kl_day / 24

    @property
    def priority_weight(self) -> float:
        """Higher weight → higher penalty for shortfall (Priority 1 ≫ 2 ≫ 3)."""
        return {1: 1_000.0, 2: 100.0, 3: 10.0}.get(self.priority_class, 10.0)


ZONES: List[ZoneConfig] = [
    ZoneConfig(
        zone_id="Z1", name="City Hospital & Critical Care",
        zone_type="hospital", priority_class=1,
        population=15_000, lpcd=135,
        tank_capacity_kl=1_200, pump_max_kl_h=250, pump_id="P-01",
    ),
    ZoneConfig(
        zone_id="Z2", name="Commercial & IT Hub",
        zone_type="commercial", priority_class=3,
        population=22_000, lpcd=135,
        tank_capacity_kl=1_500, pump_max_kl_h=300, pump_id="P-02",
    ),
    ZoneConfig(
        zone_id="Z3", name="Dense Residential Colony",
        zone_type="residential", priority_class=2,
        population=32_000, lpcd=135,
        tank_capacity_kl=1_500, pump_max_kl_h=300, pump_id="P-03",
    ),
    ZoneConfig(
        zone_id="Z4", name="Peripheral Mixed Ward",
        zone_type="mixed", priority_class=3,
        population=25_000, lpcd=135,
        tank_capacity_kl=1_200, pump_max_kl_h=250, pump_id="P-04",
    ),
]

ZONE_MAP: Dict[str, ZoneConfig] = {z.zone_id: z for z in ZONES}

# ---------------------------------------------------------------------------
# Time-of-Use Power Tariff (₹/kWh)
# ---------------------------------------------------------------------------
# kWh consumed per kL pumped (generic assumption — includes pump efficiency)
KWH_PER_KL: float = 0.4   # 0.4 kWh to lift and distribute 1 kL

def get_tariff_rate(hour: int) -> float:
    """Return ₹/kWh for the given hour (0–23)."""
    if 22 <= hour or hour < 4:          # 22:00 – 04:00  Off-peak night
        return 4.50
    elif hour < 6 or (10 <= hour < 18) or (20 <= hour < 22):  # Standard
        return 6.50
    else:                               # 06:00–10:00, 18:00–20:00  Peak
        return 9.00

TARIFF_BY_HOUR: Dict[int, float] = {h: get_tariff_rate(h) for h in range(24)}

# ---------------------------------------------------------------------------
# Data generation parameters
# ---------------------------------------------------------------------------
HISTORICAL_DAYS: int = 90
RANDOM_SEED: int = 42

# ---------------------------------------------------------------------------
# Scenario defaults
# ---------------------------------------------------------------------------
FORECAST_HORIZON_H: int = 24   # default; scenarios may override to 72

# Penalty coefficients for optimiser objective
PENALTY_SHORTAGE: float = 5_000.0   # ₹ per kL unmet (high)
PENALTY_OVERFLOW: float = 2_000.0   # ₹ per kL spilled
PENALTY_ENERGY: float   = 1.0       # weight on actual energy cost (₹)
