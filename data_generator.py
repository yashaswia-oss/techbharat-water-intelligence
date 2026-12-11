# -*- coding: utf-8 -*-
"""
data_generator.py — Generate 90-day seeded hourly historical water-ops data.

Columns produced (one row per zone per hour):
  timestamp, zone_id, zone_type, population, hour, supply_window_flag,
  day_of_week, is_holiday, event_flag, month, season, temperature_c,
  rainfall_mm, humidity_pct, heat_index, nrw_night_baseline_kl, demand_kl

Author : Bera Yashwant Pavan Kumar
Problem: C2-21
"""

from __future__ import annotations
import os
import numpy as np
import pandas as pd
from datetime import datetime, timedelta
from typing import Optional
from config import ZONES, HISTORICAL_DAYS, RANDOM_SEED

# ---------------------------------------------------------------------------
# Diurnal demand shape (fraction of daily demand used in each hour 0–23)
# ---------------------------------------------------------------------------
DIURNAL_SHAPES = {
    "hospital":    [0.030, 0.028, 0.026, 0.025, 0.028, 0.038,
                    0.055, 0.065, 0.062, 0.055, 0.050, 0.048,
                    0.050, 0.052, 0.050, 0.048, 0.050, 0.055,
                    0.055, 0.050, 0.045, 0.040, 0.035, 0.030],

    "commercial":  [0.010, 0.008, 0.007, 0.006, 0.007, 0.012,
                    0.025, 0.055, 0.080, 0.085, 0.080, 0.075,
                    0.072, 0.075, 0.075, 0.072, 0.065, 0.060,
                    0.045, 0.030, 0.020, 0.015, 0.012, 0.010],

    "residential": [0.020, 0.018, 0.016, 0.014, 0.018, 0.045,
                    0.090, 0.110, 0.095, 0.070, 0.055, 0.048,
                    0.045, 0.045, 0.048, 0.050, 0.055, 0.065,
                    0.060, 0.050, 0.040, 0.035, 0.028, 0.022],

    "mixed":       [0.020, 0.018, 0.016, 0.014, 0.018, 0.038,
                    0.065, 0.080, 0.075, 0.065, 0.058, 0.055,
                    0.055, 0.058, 0.055, 0.052, 0.058, 0.065,
                    0.055, 0.045, 0.038, 0.032, 0.025, 0.022],
}
# Normalise shapes so they sum to 1.0
for k, v in DIURNAL_SHAPES.items():
    total = sum(v)
    DIURNAL_SHAPES[k] = [x / total for x in v]


def _heat_index(T: float, RH: float) -> float:
    """Simplified Rothfusz heat-index (°C)."""
    HI = -8.78469475556 + 1.61139411 * T + 2.33854883889 * RH \
         - 0.14611605 * T * RH - 0.012308094 * T**2 \
         - 0.016424828 * RH**2 + 0.002211732 * T**2 * RH \
         + 0.00072546 * T * RH**2 - 3.582e-6 * T**2 * RH**2
    return max(HI, T)


def _season(month: int) -> str:
    if month in (3, 4, 5):
        return "spring"
    elif month in (6, 7, 8, 9):
        return "monsoon"
    elif month in (10, 11):
        return "autumn"
    else:
        return "winter"


def _supply_window_flag(hour: int, zone_type: str) -> int:
    """1 if the hour falls within the zone's typical supply window."""
    if zone_type == "residential":
        return 1 if (5 <= hour <= 9) or (17 <= hour <= 20) else 0
    elif zone_type == "commercial":
        return 1 if (8 <= hour <= 20) else 0
    elif zone_type == "hospital":
        return 1  # always
    else:
        return 1 if (6 <= hour <= 21) else 0


def generate_historical_data(
    output_path: Optional[str] = None,
    start_date: str = "2026-01-01",
    days: int = HISTORICAL_DAYS,
    seed: int = RANDOM_SEED,
) -> pd.DataFrame:
    """
    Generate synthetic but physically consistent 90-day hourly data.
    Uses a purely deterministic seeded PRNG — no network required.
    """
    rng = np.random.default_rng(seed)
    base_dt = datetime.strptime(start_date, "%Y-%m-%d")

    # Indian public holidays (simplified — 2026)
    holidays = {
        "2026-01-26", "2026-03-25", "2026-04-14",
        "2026-05-01", "2026-08-15", "2026-10-02",
        "2026-10-20", "2026-11-04", "2026-12-25",
    }

    rows = []
    for day_idx in range(days):
        dt_day = base_dt + timedelta(days=day_idx)
        date_str = dt_day.strftime("%Y-%m-%d")
        dow = dt_day.weekday()          # 0=Mon … 6=Sun
        month = dt_day.month
        is_holiday = int(date_str in holidays or dow == 6)   # Sun or holiday
        event_flag = int(rng.random() < 0.05)                # random event 5 %

        # Base weather for the day — seasonal temperature model
        base_temp = {
            1: 18, 2: 22, 3: 28, 4: 34, 5: 38,
            6: 32, 7: 30, 8: 30, 9: 31, 10: 29,
            11: 25, 12: 20,
        }[month] + rng.normal(0, 2)

        base_humid = {
            1: 55, 2: 50, 3: 45, 4: 42, 5: 40,
            6: 75, 7: 85, 8: 85, 9: 80, 10: 70,
            11: 65, 12: 60,
        }[month] + rng.normal(0, 5)
        base_humid = float(np.clip(base_humid, 20, 100))

        rain_prob = {
            1: 0.03, 2: 0.03, 3: 0.05, 4: 0.08, 5: 0.12,
            6: 0.55,  7: 0.70, 8: 0.65, 9: 0.50, 10: 0.20,
            11: 0.08, 12: 0.04,
        }[month]
        daily_rain = float(rng.exponential(8) if rng.random() < rain_prob else 0.0)

        for hour in range(24):
            # Hourly temperature variation (±4°C diurnal swing)
            temp_h = base_temp + 4 * np.sin(np.pi * (hour - 6) / 12)
            temp_h += rng.normal(0, 0.5)
            temp_h = float(np.clip(temp_h, -5, 50))

            humid_h = base_humid + rng.normal(0, 3)
            humid_h = float(np.clip(humid_h, 20, 100))
            rain_h = float(daily_rain / 3 if 2 <= hour <= 4 else 0.0)
            hi_h = _heat_index(temp_h, humid_h)

            for zone in ZONES:
                shape = DIURNAL_SHAPES[zone.zone_type]
                # Base hourly demand
                demand = zone.baseline_demand_kl_day * shape[hour]

                # Modifiers
                temp_effect = 1.0 + max(0.0, (temp_h - 30) * 0.012)
                rain_effect = 1.0 - min(0.15, rain_h * 0.005)
                weekend_effect = 1.08 if (is_holiday and zone.zone_type == "residential") else 1.0
                event_effect = 1.12 if event_flag else 1.0

                demand *= temp_effect * rain_effect * weekend_effect * event_effect
                demand += rng.normal(0, demand * 0.03)   # 3% noise
                demand = max(0.0, demand)

                # NRW night baseline (leakage ~8–12 %)
                nrw = zone.baseline_demand_kl_day * 0.10 * shape[hour] if 0 <= hour <= 4 else 0.0

                rows.append({
                    "timestamp": dt_day + timedelta(hours=hour),
                    "zone_id": zone.zone_id,
                    "zone_type": zone.zone_type,
                    "population": zone.population,
                    "hour": hour,
                    "supply_window_flag": _supply_window_flag(hour, zone.zone_type),
                    "day_of_week": dow,
                    "is_holiday": is_holiday,
                    "event_flag": event_flag,
                    "month": month,
                    "season": _season(month),
                    "temperature_c": round(temp_h, 2),
                    "rainfall_mm": round(rain_h, 2),
                    "humidity_pct": round(humid_h, 2),
                    "heat_index": round(hi_h, 2),
                    "nrw_night_baseline_kl": round(nrw, 3),
                    "demand_kl": round(demand, 3),
                })

    df = pd.DataFrame(rows)
    df.sort_values(["zone_id", "timestamp"], inplace=True)
    df.reset_index(drop=True, inplace=True)

    if output_path:
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        df.to_csv(output_path, index=False)
        print(f"[DataGen] Saved {len(df):,} rows -> {output_path}")

    return df


if __name__ == "__main__":
    df = generate_historical_data(
        output_path="data/historical_water_ops.csv"
    )
    print(df.head())
    print(df.dtypes)
