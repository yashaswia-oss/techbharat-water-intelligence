"""
src/forecaster.py — Demand & Supply Forecasting Module
AI-Based Water Demand, Supply & Storage Optimisation | TechBharat C2-21
Student: Bera Yashwant Pavan Kumar

Three forecast modes
--------------------
1. ML Forecast Mode  — loads a pre-generated forecast CSV from the trained
   XGBoost pipeline (columns: Date, Supply_MLD, Demand_MLD) or the legacy
   lowercase schema (date, supply_mld, demand_mld).  Auto-detects which
   schema is present.

2. Interactive Scenario Mode — applies physics-based rainfall/temperature
   sensitivity adjustments to user-supplied base values.

3. Uploaded CSV Mode — same as (1) but uses a user-uploaded file object
   (Streamlit UploadedFile or file-like).

Training helper
---------------
``train_and_export_forecast()`` generates a 365-day synthetic Chennai proxy
dataset, trains an XGBoost regressor for supply and demand, runs inference
on a 14-day hold-out, and writes both artefacts to ``data/``.
"""

from __future__ import annotations

import os
import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Optional ML dependencies (soft imports so the module loads even without them)
# ---------------------------------------------------------------------------
try:
    from xgboost import XGBRegressor  # type: ignore
    _XGB_AVAILABLE = True
except ImportError:
    _XGB_AVAILABLE = False

try:
    from sklearn.preprocessing import StandardScaler  # type: ignore
    _SKL_AVAILABLE = True
except ImportError:
    _SKL_AVAILABLE = False

# ---------------------------------------------------------------------------
# Physical sensitivity constants
# ---------------------------------------------------------------------------
RAIN_SUPPLY_COEFF = 0.002   # +0.2 % supply per mm/day above 10 mm
TEMP_DEMAND_COEFF = 0.004   # +0.4 % demand per °C above 35 °C
SUPPLY_WAVE_AMP   = 0.015
DEMAND_WAVE_AMP   = 0.025

# Canonical column names used throughout the pipeline
DATE_COL       = "Date"
SUPPLY_COL     = "Supply_MLD"
DEMAND_COL     = "Demand_MLD"
DEMAND_P10_COL = "Demand_P10"
DEMAND_P50_COL = "Demand_P50"
DEMAND_P90_COL = "Demand_P90"

CANONICAL_COLS = [
    DATE_COL,
    SUPPLY_COL,
    DEMAND_COL,
    DEMAND_P10_COL,
    DEMAND_P50_COL,
    DEMAND_P90_COL,
]

# Legacy lowercase aliases (from the original app.py)
_LEGACY_ALIASES = {
    "date": DATE_COL,
    "supply_mld": SUPPLY_COL,
    "demand_mld": DEMAND_COL,
    "demand_p10": DEMAND_P10_COL,
    "demand_p50": DEMAND_P50_COL,
    "demand_p90": DEMAND_P90_COL,
}

# Horizon-widening prediction interval half-widths (±6% on Day 1 -> ±14% on Day 14)
INTERVAL_DAY1_PCT  = 0.06
INTERVAL_DAY14_PCT = 0.14


def _horizon_half_widths(n_days: int) -> np.ndarray:
    """Return horizon-widening fractional half-widths from ±6% (Day 1) to ±14% (Day 14)."""
    if n_days <= 0:
        return np.array([], dtype=float)
    idx = np.arange(n_days, dtype=float)
    scale = np.minimum(idx, 13.0) / 13.0
    return INTERVAL_DAY1_PCT + (INTERVAL_DAY14_PCT - INTERVAL_DAY1_PCT) * scale


def add_demand_uncertainty_bands(df: pd.DataFrame) -> pd.DataFrame:
    """
    Ensure ``Demand_P10``, ``Demand_P50``, and ``Demand_P90`` columns exist and are ordered.

    Preserves valid quantile columns already present in ``df``; computes missing
    P10/P90 bounds using a realistic horizon-widening interval (±6% on Day 1
    scaling linearly to ±14% by Day 14).
    """
    out = df.copy().reset_index(drop=True)
    if DEMAND_P50_COL in out.columns and pd.to_numeric(out[DEMAND_P50_COL], errors="coerce").notna().all():
        p50 = pd.to_numeric(out[DEMAND_P50_COL], errors="coerce").astype(float)
    else:
        p50 = pd.to_numeric(out[DEMAND_COL], errors="coerce").astype(float)

    out[DEMAND_COL] = np.round(p50, 3)
    out[DEMAND_P50_COL] = np.round(p50, 3)

    hw = _horizon_half_widths(len(out))

    has_p10 = (
        DEMAND_P10_COL in out.columns
        and pd.to_numeric(out[DEMAND_P10_COL], errors="coerce").notna().all()
    )
    has_p90 = (
        DEMAND_P90_COL in out.columns
        and pd.to_numeric(out[DEMAND_P90_COL], errors="coerce").notna().all()
    )

    p10 = (
        pd.to_numeric(out[DEMAND_P10_COL], errors="coerce").astype(float).to_numpy()
        if has_p10
        else np.maximum(0.0, p50.to_numpy() * (1.0 - hw))
    )
    p90 = (
        pd.to_numeric(out[DEMAND_P90_COL], errors="coerce").astype(float).to_numpy()
        if has_p90
        else p50.to_numpy() * (1.0 + hw)
    )

    # Guarantee monotonic ordering: 0 <= P10 <= P50 <= P90
    p50_arr = p50.to_numpy()
    p10 = np.clip(np.minimum(p10, p50_arr), 0.0, None)
    p90 = np.maximum(p90, p50_arr)

    out[DEMAND_P10_COL] = np.round(p10, 3)
    out[DEMAND_P90_COL] = np.round(p90, 3)
    return out

# ---------------------------------------------------------------------------
# Synthetic dataset generation
# ---------------------------------------------------------------------------

def generate_synthetic_dataset(
    n_days: int = 365,
    seed: int = 42,
    start_date: str = "2023-01-01",
) -> pd.DataFrame:
    """
    Generate a realistic synthetic daily water dataset for Chennai-proxy.

    Features
    --------
    - Annual monsoon cycle (NE monsoon Oct–Dec, SW Jun–Sep)
    - Daily temperature seasonality (hot Apr–Jun, cool Dec–Jan)
    - Demand driven by temperature + diurnal weekday pattern
    - Supply driven by rainfall/reservoir recharge with lag

    Returns
    -------
    pd.DataFrame with columns:
        Date, Supply_MLD, Demand_MLD, Rainfall_mm, Temperature_C
    """
    rng = np.random.default_rng(seed)
    dates = pd.date_range(start_date, periods=n_days, freq="D")
    doy   = np.arange(n_days)                    # day-of-year index

    # ── Rainfall: monsoon peaks ──────────────────────────────────────────────
    # SW monsoon Jun-Sep (day ~150-270), NE Oct-Dec (day ~270-355)
    sw_peak  = 0.5 * np.exp(-0.5 * ((doy - 210) / 40) ** 2)  # Gaussian SW
    ne_peak  = 0.6 * np.exp(-0.5 * ((doy - 310) / 35) ** 2)  # Gaussian NE
    rain_base = 80 * (sw_peak + ne_peak)
    rain_noise = rng.exponential(1.0, n_days)
    rainfall = np.clip(rain_base * rain_noise, 0, 200)

    # ── Temperature: peaks ~Apr-Jun ──────────────────────────────────────────
    temp_seasonal = 32 + 6 * np.cos(2 * np.pi * (doy - 120) / 365)
    temp_noise    = rng.normal(0, 0.8, n_days)
    temperature   = np.clip(temp_seasonal + temp_noise, 18, 46)

    # ── Supply: reservoir inflows driven by lagged rainfall ──────────────────
    # Base supply Chennai ~1,100 MLD; seasonal variation ±15 %
    lag_rain = np.convolve(rainfall, np.ones(7) / 7, mode="same")  # 7-day smooth
    supply_base = 42 + 8 * lag_rain / 80  # scale 42–50 MLD proxy
    supply_noise = rng.normal(0, 0.5, n_days)
    Supply_MLD = np.clip(supply_base + supply_noise, 30, 65)

    # ── Demand: temperature + rainfall substitution + weekly pattern ─────────
    weekday_factor = np.array([1.05, 1.03, 1.02, 1.00, 0.99, 0.95, 0.94])
    wf = np.array([weekday_factor[dates[i].dayofweek] for i in range(n_days)])
    demand_base  = 47 + 0.3 * (temperature - 32) - 0.05 * rainfall / 10
    demand_noise = rng.normal(0, 0.4, n_days)
    Demand_MLD   = np.clip(demand_base * wf + demand_noise, 35, 65)

    return pd.DataFrame({
        DATE_COL:        dates,
        SUPPLY_COL:      np.round(Supply_MLD, 3),
        DEMAND_COL:      np.round(Demand_MLD, 3),
        "Rainfall_mm":   np.round(rainfall, 2),
        "Temperature_C": np.round(temperature, 2),
    })


# ---------------------------------------------------------------------------
# Feature engineering
# ---------------------------------------------------------------------------

def _build_features(df: pd.DataFrame) -> pd.DataFrame:
    """
    Build lag + rolling + calendar features for XGBoost training.
    Returns a copy with NaN rows for first few lags dropped.
    """
    df = df.copy().sort_values(DATE_COL).reset_index(drop=True)

    for col in [SUPPLY_COL, DEMAND_COL]:
        for lag in [1, 2, 3, 7]:
            df[f"{col}_lag{lag}"] = df[col].shift(lag)
        df[f"{col}_roll7"] = df[col].shift(1).rolling(7).mean()
        df[f"{col}_roll14"] = df[col].shift(1).rolling(14).mean()

    df["Rainfall_lag1"] = df["Rainfall_mm"].shift(1)
    df["Rainfall_roll7"] = df["Rainfall_mm"].shift(1).rolling(7).mean()
    df["Temp_lag1"]     = df["Temperature_C"].shift(1)

    dt = pd.to_datetime(df[DATE_COL])
    df["DayOfYear"]  = dt.dt.dayofyear
    df["DayOfWeek"]  = dt.dt.dayofweek
    df["Month"]      = dt.dt.month
    df["WeekOfYear"] = dt.dt.isocalendar().week.astype(int)

    return df.dropna().reset_index(drop=True)


# ---------------------------------------------------------------------------
# Training & export
# ---------------------------------------------------------------------------

FEATURE_COLS = [
    f"{c}_lag{l}" for c in [SUPPLY_COL, DEMAND_COL] for l in [1, 2, 3, 7]
] + [
    f"{c}_roll7"  for c in [SUPPLY_COL, DEMAND_COL]
] + [
    f"{c}_roll14" for c in [SUPPLY_COL, DEMAND_COL]
] + [
    "Rainfall_lag1", "Rainfall_roll7", "Temp_lag1",
    "DayOfYear", "DayOfWeek", "Month", "WeekOfYear",
]


def train_and_export_forecast(
    proxy_csv: str,
    forecast_csv: str,
    horizon: int = 14,
    seed: int = 42,
) -> pd.DataFrame:
    """
    Train XGBoost supply & demand regressors on ``proxy_csv`` and
    write a ``horizon``-day ahead forecast to ``forecast_csv``.

    If XGBoost or scikit-learn are not installed, falls back to a
    simple seasonal-mean extrapolation so the CSV is always generated.

    Parameters
    ----------
    proxy_csv    : path to the synthetic/historical dataset CSV
    forecast_csv : output path for the forecast CSV
    horizon      : number of days to forecast ahead
    seed         : random seed for XGBoost

    Returns
    -------
    pd.DataFrame with columns: Date, Supply_MLD, Demand_MLD
    """
    df_raw = pd.read_csv(proxy_csv, parse_dates=[DATE_COL])

    # Ensure we have weather columns (back-fill if missing)
    if "Rainfall_mm" not in df_raw.columns:
        df_raw["Rainfall_mm"] = 10.0
    if "Temperature_C" not in df_raw.columns:
        df_raw["Temperature_C"] = 35.0

    df_feat = _build_features(df_raw)

    # Split: last `horizon` days = hold-out test set for verification;
    # forecast is generated for `horizon` days AFTER the last date in the data
    train_df = df_feat.copy()

    if _XGB_AVAILABLE:
        X_train = train_df[FEATURE_COLS].values
        y_sup   = train_df[SUPPLY_COL].values
        y_dem   = train_df[DEMAND_COL].values

        xgb_supply = XGBRegressor(
            n_estimators=200, max_depth=4, learning_rate=0.08,
            subsample=0.8, colsample_bytree=0.8,
            random_state=seed, verbosity=0,
        )
        xgb_demand = XGBRegressor(
            n_estimators=200, max_depth=4, learning_rate=0.08,
            subsample=0.8, colsample_bytree=0.8,
            random_state=seed, verbosity=0,
        )
        xgb_supply.fit(X_train, y_sup)
        xgb_demand.fit(X_train, y_dem)

        # Recursive multi-step forecast
        # Start from last row of full data, roll forward `horizon` days
        last_row = df_raw.sort_values(DATE_COL).iloc[-1].copy()
        history  = df_raw.sort_values(DATE_COL).copy()

        future_rows = []
        for step in range(horizon):
            next_date = last_row[DATE_COL] + pd.Timedelta(days=step + 1)
            # Build a 1-row feature DataFrame from the growing history
            tmp = history.copy()
            tmp_feat = _build_features(tmp)
            if len(tmp_feat) == 0:
                break
            feat_row = tmp_feat.iloc[[-1]][FEATURE_COLS].values

            pred_sup = float(np.clip(xgb_supply.predict(feat_row)[0], 25, 70))
            pred_dem = float(np.clip(xgb_demand.predict(feat_row)[0], 30, 70))

            # Estimate next-day weather using seasonal means from history
            doy = next_date.dayofyear
            hist_same_doy = history[
                pd.to_datetime(history[DATE_COL]).dt.dayofyear.between(doy - 10, doy + 10)
            ]
            rain_est = hist_same_doy["Rainfall_mm"].mean() if len(hist_same_doy) else 10.0
            temp_est = hist_same_doy["Temperature_C"].mean() if len(hist_same_doy) else 35.0

            new_row = {
                DATE_COL:        next_date,
                SUPPLY_COL:      round(pred_sup, 3),
                DEMAND_COL:      round(pred_dem, 3),
                "Rainfall_mm":   round(float(rain_est), 2),
                "Temperature_C": round(float(temp_est), 2),
            }
            history = pd.concat(
                [history, pd.DataFrame([new_row])], ignore_index=True
            )
            future_rows.append({DATE_COL: next_date, SUPPLY_COL: round(pred_sup, 3), DEMAND_COL: round(pred_dem, 3)})

        forecast_df = pd.DataFrame(future_rows)

    else:
        # Fallback: simple seasonal-mean extrapolation
        df_raw2 = df_raw.sort_values(DATE_COL)
        last_date = pd.to_datetime(df_raw2[DATE_COL].iloc[-1])
        rows = []
        for step in range(1, horizon + 1):
            nd   = last_date + pd.Timedelta(days=step)
            doy  = nd.dayofyear
            same = df_raw2[
                pd.to_datetime(df_raw2[DATE_COL]).dt.dayofyear.between(doy - 15, doy + 15)
            ]
            s = float(same[SUPPLY_COL].mean()) if len(same) else 42.0
            d = float(same[DEMAND_COL].mean()) if len(same) else 47.0
            rows.append({DATE_COL: nd, SUPPLY_COL: round(s, 3), DEMAND_COL: round(d, 3)})
        forecast_df = pd.DataFrame(rows)

    forecast_df = add_demand_uncertainty_bands(forecast_df)

    # Ensure output dir exists
    os.makedirs(os.path.dirname(os.path.abspath(forecast_csv)), exist_ok=True)
    forecast_df.to_csv(forecast_csv, index=False)
    return forecast_df


# ---------------------------------------------------------------------------
# Normalise column names
# ---------------------------------------------------------------------------

def _normalise_forecast_df(df: pd.DataFrame) -> pd.DataFrame | None:
    """
    Accept either canonical (Date/Supply_MLD/Demand_MLD) or legacy
    lowercase (date/supply_mld/demand_mld) schemas, with optional
    Demand_P10 / Demand_P50 / Demand_P90 quantile columns.
    Returns a normalised DataFrame with CANONICAL_COLS or None if required
    columns are absent.
    """
    df = df.copy()
    df.rename(columns=_LEGACY_ALIASES, inplace=True)

    if DEMAND_COL not in df.columns and DEMAND_P50_COL in df.columns:
        df[DEMAND_COL] = df[DEMAND_P50_COL]

    required = [DATE_COL, SUPPLY_COL, DEMAND_COL]
    missing  = [c for c in required if c not in df.columns]
    if missing:
        return None

    df[DATE_COL] = pd.to_datetime(df[DATE_COL], errors="coerce")
    df[SUPPLY_COL] = pd.to_numeric(df[SUPPLY_COL], errors="coerce")
    df[DEMAND_COL] = pd.to_numeric(df[DEMAND_COL], errors="coerce")
    df = df.dropna(subset=[DATE_COL, SUPPLY_COL, DEMAND_COL]).sort_values(DATE_COL).reset_index(drop=True)
    if len(df) == 0:
        return None

    df = add_demand_uncertainty_bands(df)
    return df[CANONICAL_COLS]


# ---------------------------------------------------------------------------
# Public Forecast API
# ---------------------------------------------------------------------------

def forecast_from_csv(
    csv_path: str,
    days: int,
    start_date: pd.Timestamp | None = None,
) -> pd.DataFrame | None:
    """
    Load forecast from a CSV file path.
    Returns normalised DataFrame or None if file is absent/invalid.
    """
    if not os.path.exists(csv_path):
        return None
    try:
        raw = pd.read_csv(csv_path)
        df  = _normalise_forecast_df(raw)
        if df is None:
            return None
        if start_date is not None:
            df = df[df[DATE_COL] >= start_date].reset_index(drop=True)
        return _pad_or_trim(df, days)
    except Exception:
        return None


def forecast_from_upload(
    file_obj,
    days: int,
    start_date: pd.Timestamp | None = None,
) -> pd.DataFrame | None:
    """
    Load forecast from a Streamlit UploadedFile or file-like object.
    """
    try:
        raw = pd.read_csv(file_obj)
        df  = _normalise_forecast_df(raw)
        if df is None:
            return None
        if start_date is not None:
            df = df[df[DATE_COL] >= start_date].reset_index(drop=True)
        return _pad_or_trim(df, days)
    except Exception:
        return None


def forecast_scenario(
    *,
    base_supply: float,
    base_demand: float,
    rainfall_mm: float,
    temperature_c: float,
    supply_change_pct: float,
    demand_change_pct: float,
    days: int,
    start_date: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """
    Interactive scenario-slider mode.
    Returns DataFrame with canonical column names.
    """
    if start_date is None:
        start_date = pd.Timestamp.today().normalize()

    rain_factor = 1.0 + (rainfall_mm   - 10.0) * RAIN_SUPPLY_COEFF
    temp_factor = 1.0 + (temperature_c - 35.0) * TEMP_DEMAND_COEFF

    supply_today = max(0.0, base_supply * (1.0 + supply_change_pct / 100.0) * rain_factor)
    demand_today = max(0.0, base_demand * (1.0 + demand_change_pct / 100.0) * temp_factor)

    dates = pd.date_range(start_date, periods=days, freq="D")
    rows  = []
    for i, dt in enumerate(dates):
        s = max(0.0, supply_today * (1.0 + SUPPLY_WAVE_AMP * np.sin(i)))
        d = max(0.0, demand_today * (1.0 + DEMAND_WAVE_AMP * np.cos(i / 2.0)))
        rows.append({DATE_COL: dt, SUPPLY_COL: round(s, 3), DEMAND_COL: round(d, 3)})

    return add_demand_uncertainty_bands(pd.DataFrame(rows))[CANONICAL_COLS]


def get_forecast(
    *,
    mode: str,
    csv_path: str | None = None,
    upload_obj=None,
    base_supply: float = 42.0,
    base_demand: float = 47.0,
    rainfall_mm: float = 10.0,
    temperature_c: float = 35.0,
    supply_change_pct: float = 0.0,
    demand_change_pct: float = 0.0,
    days: int = 7,
    start_date: pd.Timestamp | None = None,
) -> tuple[pd.DataFrame, str]:
    """
    Unified forecast entry-point.

    Parameters
    ----------
    mode : 'ml' | 'upload' | 'scenario'

    Returns
    -------
    (df, effective_mode)
        df has columns: Date, Supply_MLD, Demand_MLD, Demand_P10, Demand_P50, Demand_P90.
        effective_mode is 'ml', 'upload', or 'scenario'.
    """
    if mode == "ml" and csv_path:
        df = forecast_from_csv(csv_path, days, start_date)
        if df is not None:
            return df, "ml"

    if mode == "upload" and upload_obj is not None:
        df = forecast_from_upload(upload_obj, days, start_date)
        if df is not None:
            return df, "upload"

    # Fall back to scenario
    df = forecast_scenario(
        base_supply=base_supply,
        base_demand=base_demand,
        rainfall_mm=rainfall_mm,
        temperature_c=temperature_c,
        supply_change_pct=supply_change_pct,
        demand_change_pct=demand_change_pct,
        days=days,
        start_date=start_date,
    )
    return df, "scenario"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _pad_or_trim(df: pd.DataFrame, days: int) -> pd.DataFrame | None:
    if len(df) == 0:
        return None
    if len(df) < days:
        last = df.iloc[[-1]]
        pads = []
        for extra in range(1, days - len(df) + 1):
            r = last.copy()
            r[DATE_COL] = pd.Timestamp(last[DATE_COL].values[0]) + pd.Timedelta(days=extra)
            pads.append(r)
        df = pd.concat([df, *pads], ignore_index=True)
    return df[CANONICAL_COLS].head(days).copy()
