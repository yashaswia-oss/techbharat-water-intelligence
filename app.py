"""
app.py — Unified Water Intelligence Dashboard
AI-Based Water Demand, Supply & Storage Optimisation | TechBharat C2-21
Students: Yashaswi Arja,Bera Yashwant Pavan Kumar

Integrates both operational scenario suites in one application:
  1. Track C + A + B — Bulk Storage & Monsoon Planner (1–14 day daily horizon):
       Track C — Bulk storage & monsoon simulation
       Track A — ML demand/supply forecasting (XGBoost trained on Chennai proxy)
       Track B — LP replenishment optimiser (PuLP / HiGHS) + AI Shift-Handover Copilot
  2. Track A + B — Multi-Zone Control Room (24–72h hourly S1–S5 scenarios):
       Track A — LightGBM hourly P10/P50/P90 zone demand forecasting & early-warning alerts
       Track B — Tariff-aware multi-zone LP/MIP pump scheduler & priority fairness

Run:
    streamlit run app.py
"""

from __future__ import annotations

import json
import os
import sys
import warnings

warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

# ── Make local modules and src/ importable from workspace root ──────────────
_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.forecaster import (
    DATE_COL,
    SUPPLY_COL,
    DEMAND_COL,
    get_forecast,
    train_and_export_forecast,
    generate_synthetic_dataset,
    _XGB_AVAILABLE,
)
from src.simulator import build_schedule_df, compare_schedules, compute_kpis
from src.optimizer import LOW_SP, HIGH_SP, _PULP_AVAILABLE
from src.copilot import generate_operator_brief_with_meta, _GENAI_AVAILABLE

from config import (
    ZONES,
    ZONE_MAP,
    TARIFF_BY_HOUR,
    SUMP_INITIAL_KL,
    WTP_NORMAL_KL_H,
    WTP_DROUGHT_KL_H,
)
from data_generator import generate_historical_data
from track_a_forecast import TrackAForecaster
from track_b_optimizer import TrackBOptimizer
from scenarios import get_scenario

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
DATA_DIR          = os.path.join(_ROOT, "data")
OUTPUT_DIR        = os.path.join(_ROOT, "outputs")
PROXY_CSV         = os.path.join(DATA_DIR, "chennai_water_proxy.csv")
FORECAST_CSV      = os.path.join(DATA_DIR, "forecast_output.csv")
HISTORICAL_CSV    = os.path.join(DATA_DIR, "historical_water_ops.csv")

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)

# ---------------------------------------------------------------------------
# Compatibility helper for Streamlit width vs deprecated use_container_width
# ---------------------------------------------------------------------------
_ST_VER = tuple(int(x) for x in st.__version__.split(".")[:2])
_FULL_WIDTH_KW = {"width": "stretch"} if _ST_VER >= (1, 50) else {"use_container_width": True}

ZONE_COLORS = {"Z1": "#2196F3", "Z2": "#FF9800", "Z3": "#F44336", "Z4": "#4CAF50"}
TARIFF_COLORS = {
    4.50: "rgba(76,175,80,0.12)",
    6.50: "rgba(255,235,59,0.08)",
    9.00: "rgba(244,67,54,0.12)",
}

# ---------------------------------------------------------------------------
# Page config & shared styling
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="💧 Water Intelligence | C2-21",
    page_icon="💧",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
      .headline-banner {
        background: linear-gradient(90deg, rgba(13,65,157,0.18), rgba(31,111,235,0.14));
        border-radius: 10px;
        padding: 14px 20px;
        margin-bottom: 16px;
        border-left: 4px solid #1f6feb;
      }
    </style>
    """,
    unsafe_allow_html=True,
)


# ---------------------------------------------------------------------------
# Cached loaders for Multi-Zone PoC mode
# ---------------------------------------------------------------------------
@st.cache_data(show_spinner="Generating / loading 90-day historical dataset …")
def load_historical() -> pd.DataFrame:
    if os.path.exists(HISTORICAL_CSV):
        return pd.read_csv(HISTORICAL_CSV, parse_dates=["timestamp"])
    return generate_historical_data(output_path=HISTORICAL_CSV)


@st.cache_resource(show_spinner="Training Track A LightGBM forecaster …")
def train_poc_forecaster(data_hash: str) -> TrackAForecaster:
    hist_df = load_historical()
    fc = TrackAForecaster()
    fc.train(hist_df)
    return fc


@st.cache_data(show_spinner="Running Track A + Track B …")
def run_poc_scenario(
    scenario_id: str,
    temp_override: float,
    wtp_mld: float,
    trip_start: int,
    trip_end: int,
):
    forecaster = train_poc_forecaster("v1")
    sc = get_scenario(scenario_id)

    if temp_override != 0:
        for row in sc.forecast_rows:
            row["temperature_c"] = float(np.clip(row["temperature_c"] + temp_override, 20, 50))
            row["heat_index"] = row["temperature_c"] + 0.5 * max(0, row.get("humidity_pct", 50) - 40)

    wtp_kl_h = wtp_mld * 1000 / 24
    sc_wtp = wtp_kl_h if abs(wtp_mld - (WTP_NORMAL_KL_H * 24 / 1000)) > 1e-6 else sc.wtp_inflow_kl_h
    trip = (trip_start, trip_end) if trip_end > trip_start else sc.pump_trip_window

    payload = forecaster.run_forecast(
        scenario_id=sc.scenario_id,
        forecast_rows=sc.forecast_rows,
        initial_tank_levels_kl=sc.initial_tank_levels_kl,
        wtp_inflow_kl_h=sc_wtp,
        weather_overrides=sc.weather_overrides,
        pump_trip_window=trip,
        horizon_hours=sc.horizon_hours,
    )

    optimizer = TrackBOptimizer(sump_initial_kl=SUMP_INITIAL_KL)
    plan = optimizer.run(
        payload,
        pump_trip_window=trip,
        use_p90_for_planning=sc.use_p90_for_planning,
        sector_supply_cap_kl_h=getattr(sc, "sector_supply_cap_kl_h", None),
    )

    payload.to_json(path=os.path.join(OUTPUT_DIR, "track_a_output.json"))
    plan.to_json(path=os.path.join(OUTPUT_DIR, "track_b_plan.json"))
    return payload, plan, sc


# ---------------------------------------------------------------------------
# Plot helpers — Mode 1 (Bulk Storage & Monsoon)
# ---------------------------------------------------------------------------
def _supply_demand_fig(
    df_plot: pd.DataFrame,
    title: str,
    is_conservative: bool = False,
) -> go.Figure:
    fig = go.Figure()

    has_bands = all(
        col in df_plot.columns
        for col in ("Demand P10 (ML)", "Demand P50 (ML)", "Demand P90 (ML)")
    )
    if has_bands:
        p90_label = "Demand P90 (Peak Target)" if is_conservative else "Demand P90 (90th pct)"
        fig.add_trace(go.Scatter(
            x=df_plot["Date"],
            y=df_plot["Demand P90 (ML)"],
            name=p90_label,
            mode="lines",
            line=dict(
                color="rgba(214,39,40,0.55)" if is_conservative else "rgba(214,39,40,0.35)",
                width=2 if is_conservative else 1,
                dash="dot",
            ),
        ))
        fig.add_trace(go.Scatter(
            x=df_plot["Date"],
            y=df_plot["Demand P10 (ML)"],
            name="Demand P10–P90 Band",
            mode="lines",
            fill="tonexty",
            fillcolor="rgba(214,39,40,0.14)",
            line=dict(color="rgba(214,39,40,0.30)", width=1, dash="dot"),
        ))
        fig.add_trace(go.Scatter(
            x=df_plot["Date"],
            y=df_plot["Demand P50 (ML)"],
            name="Zone Demand (P50 Median)",
            mode="lines+markers",
            line=dict(color="#d62728", width=2.5),
        ))
    else:
        fig.add_trace(go.Scatter(
            x=df_plot["Date"],
            y=df_plot["Zone Demand (ML)"],
            name="Zone Demand",
            mode="lines+markers",
            line=dict(color="#d62728", width=2),
        ))

    fig.add_trace(go.Scatter(
        x=df_plot["Date"],
        y=df_plot["Reservoir Supply (ML)"],
        name="Reservoir Supply",
        mode="lines+markers",
        line=dict(color="#1f77b4", width=2),
    ))
    fig.add_trace(go.Scatter(
        x=df_plot["Date"],
        y=df_plot["Scheduled Pump (ML)"],
        name="Scheduled Pump",
        mode="lines+markers",
        line=dict(color="#2ca02c", width=2, dash="dash"),
    ))
    fig.add_trace(go.Bar(
        x=df_plot["Date"],
        y=df_plot["Unmet Demand (ML)"],
        name="Unmet Demand",
        marker_color="rgba(214,39,40,0.3)",
        yaxis="y",
    ))
    fig.update_layout(
        title=title,
        yaxis_title="ML / day",
        legend=dict(orientation="h", yanchor="bottom", y=1.02),
        height=420,
        hovermode="x unified",
    )
    return fig


def _storage_fig(df_plot: pd.DataFrame, title: str) -> go.Figure:
    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=df_plot["Date"],
        y=df_plot["OHT Storage (%)"],
        fill="tozeroy",
        fillcolor="rgba(31,119,180,0.15)",
        name="OHT Storage (%)",
        line=dict(color="#1f77b4", width=2),
    ))
    if df_plot["Overflow (ML)"].sum() > 0:
        fig.add_trace(go.Bar(
            x=df_plot["Date"],
            y=df_plot["Overflow (ML)"],
            name="Overflow (ML)",
            marker_color="rgba(255,127,14,0.5)",
            yaxis="y2",
        ))
        fig.update_layout(
            yaxis2=dict(title="Overflow (ML)", overlaying="y", side="right", showgrid=False),
        )
    fig.add_hline(
        y=LOW_SP * 100,
        line_dash="dash",
        line_color="red",
        annotation_text=f"Low set-point {LOW_SP*100:.0f}%",
        annotation_position="bottom right",
    )
    fig.add_hline(
        y=HIGH_SP * 100,
        line_dash="dash",
        line_color="orange",
        annotation_text=f"High set-point {HIGH_SP*100:.0f}%",
        annotation_position="top right",
    )
    fig.update_layout(
        title=title,
        yaxis=dict(title="OHT Level (%)", range=[0, 110]),
        height=420,
        hovermode="x unified",
    )
    return fig


# ---------------------------------------------------------------------------
# Mode 1: Track C + Track A + Track B (Bulk Storage & Monsoon Planner)
# ---------------------------------------------------------------------------
def render_bulk_monsoon_mode() -> None:
    st.markdown(
        "Integrates **Track C** (Bulk Storage & Monsoon) + **Track A** (Forecast & Foresee) "
        "+ **Track B** (LP Replenishment Optimiser) over a **1–14 day daily horizon**."
    )

    # Auto-generate data artefacts if missing
    if not os.path.exists(FORECAST_CSV):
        with st.spinner("🔧 First run — generating synthetic dataset and training XGBoost forecaster…"):
            try:
                if not os.path.exists(PROXY_CSV):
                    df_proxy = generate_synthetic_dataset(n_days=365, seed=42)
                    df_proxy.to_csv(PROXY_CSV, index=False)
                train_and_export_forecast(
                    proxy_csv=PROXY_CSV,
                    forecast_csv=FORECAST_CSV,
                    horizon=14,
                )
                st.success(
                    "✅ XGBoost forecast model trained and 14-day forecast saved to "
                    "`data/forecast_output.csv`.",
                    icon="✅",
                )
            except Exception as e:
                st.warning(f"⚠️ Could not auto-generate forecast: {e}. Using scenario sliders.")

    with st.sidebar:
        st.header("⚙️ Bulk & Monsoon Controls")

        st.subheader("📡 Input Mode")
        input_mode = st.radio(
            "Forecast data source",
            [
                "🤖 ML Forecast (XGBoost)",
                "📤 Upload CSV",
                "🎚️ Interactive Scenario Sliders",
            ],
            help=(
                "ML Forecast loads the pre-trained XGBoost output. "
                "Upload CSV accepts your own Date/Supply_MLD/Demand_MLD file. "
                "Sliders use physics-based sensitivity adjustments."
            ),
        )

        uploaded_file = None
        if input_mode == "📤 Upload CSV":
            uploaded_file = st.file_uploader(
                "Upload forecast CSV",
                type=["csv"],
                help="Required columns: Date (or date), Supply_MLD (or supply_mld), Demand_MLD (or demand_mld)",
            )

        st.subheader("Track C — Bulk Storage & Monsoon")
        base_supply   = st.number_input("Available reservoir supply (MLD)", min_value=0.0, value=42.0, step=1.0)
        rainfall      = st.slider("Rainfall outlook (mm/day)", 0, 100, 10)
        supply_change = st.slider("Supply adjustment (%)", -50, 50, 0)

        st.subheader("Track A — Forecast & Foresee")
        base_demand   = st.number_input("Predicted zone demand (MLD)", min_value=0.0, value=47.0, step=1.0)
        temperature   = st.slider("Temperature (°C)", 15, 50, 35)
        demand_change = st.slider("Demand adjustment (%)", -30, 50, 0)

        st.subheader("🏗️ Planning Horizon & Tank")
        days             = st.slider("Forecast horizon (days)", 1, 14, 7)
        starting_storage = st.slider("Starting storage level (%)", 0, 100, 75)
        storage_capacity = st.number_input("Total usable storage capacity (ML)", min_value=1.0, value=100.0, step=5.0)
        daily_pump_limit = st.number_input("Maximum daily pumping (ML)", min_value=0.0, value=50.0, step=1.0)

        st.subheader("⚡ Optimiser (Track B)")
        if _PULP_AVAILABLE:
            use_optimizer = st.checkbox(
                "Enable LP Optimiser",
                value=True,
                help="Uses PuLP/HiGHS LP solver to minimise unmet demand.",
            )
            conservative_mode = st.toggle(
                "Conservative Safety Mode (Optimize for P90 Peak Demand)",
                value=False,
                help=(
                    "OFF: Optimise against median (P50) demand. "
                    "ON: Optimise against worst-case 90th-percentile (P90) demand "
                    "while enforcing the 20%–95% OHT envelope for risk-averse buffer pre-charging."
                ),
            )
            compare_mode = st.checkbox("Compare LP vs Greedy side-by-side", value=False)
        else:
            st.warning("PuLP not installed — using Greedy baseline only.")
            use_optimizer = False
            conservative_mode = st.toggle(
                "Conservative Safety Mode (Optimize for P90 Peak Demand)",
                value=False,
                help="Evaluate and dispatch against 90th-percentile (P90) peak demand.",
            )
            compare_mode = False

        with st.expander("🤖 Shift-Handover Brief (Optional Gemini AI)"):
            gemini_api_key_input = st.text_input(
                "Gemini API Key (optional)",
                type="password",
                placeholder="Uses GEMINI_API_KEY env var or offline analytics",
                help=(
                    "Leave blank to use the built-in deterministic offline analytical brief, "
                    "or enter a Gemini API key (or set GEMINI_API_KEY) for AI-synthesised handover notes."
                ),
            )

        st.subheader("🔄 Retrain Model")
        if st.button("Retrain XGBoost Forecaster", disabled=not _XGB_AVAILABLE):
            with st.spinner("Training…"):
                try:
                    if not os.path.exists(PROXY_CSV):
                        df_proxy = generate_synthetic_dataset(n_days=365, seed=42)
                        df_proxy.to_csv(PROXY_CSV, index=False)
                    train_and_export_forecast(
                        proxy_csv=PROXY_CSV, forecast_csv=FORECAST_CSV, horizon=14
                    )
                    st.success("Model retrained and forecast updated!")
                except Exception as exc:
                    st.error(f"Training failed: {exc}")

    # Forecast
    mode_map = {
        "🤖 ML Forecast (XGBoost)":        "ml",
        "📤 Upload CSV":                    "upload",
        "🎚️ Interactive Scenario Sliders": "scenario",
    }
    eff_mode_key = mode_map[input_mode]

    forecast_df, effective_mode = get_forecast(
        mode=eff_mode_key,
        csv_path=FORECAST_CSV if eff_mode_key == "ml" else None,
        upload_obj=uploaded_file,
        base_supply=float(base_supply),
        base_demand=float(base_demand),
        rainfall_mm=float(rainfall),
        temperature_c=float(temperature),
        supply_change_pct=float(supply_change),
        demand_change_pct=float(demand_change),
        days=days,
    )
    forecast_df = forecast_df.head(days).copy()

    if eff_mode_key == "ml" and effective_mode == "scenario":
        st.warning(
            "⚠️ ML forecast CSV not found or invalid — falling back to Interactive Scenario mode. "
            "Click **Retrain XGBoost Forecaster** in the sidebar to regenerate it.",
            icon="⚠️",
        )
    elif eff_mode_key == "upload" and effective_mode == "scenario":
        st.warning(
            "⚠️ Uploaded CSV could not be parsed — falling back to Scenario Sliders. "
            "Ensure columns: Date, Supply_MLD, Demand_MLD.",
            icon="⚠️",
        )

    MODE_LABELS = {
        "ml":       "🤖 XGBoost ML Forecast",
        "upload":   "📤 Uploaded CSV",
        "scenario": "🎚️ Interactive Scenario",
    }
    opt_basis_badge = (
        "🛡️ **Conservative P90 Peak Demand**"
        if conservative_mode
        else "📐 **Expected P50 Median Demand**"
    )
    st.markdown(
        f"**Active forecast mode:** {MODE_LABELS.get(effective_mode, effective_mode)} · "
        f"**Optimisation basis:** {opt_basis_badge}"
    )

    kw = dict(
        starting_storage_pct=float(starting_storage),
        storage_capacity_ml=float(storage_capacity),
        daily_pump_limit_ml=float(daily_pump_limit),
        conservative_mode=bool(conservative_mode),
    )

    if compare_mode and _PULP_AVAILABLE:
        opt_df, greedy_df = compare_schedules(forecast_df, **kw)
        schedule_df    = opt_df
        schedule_label = "LP Optimised (P90 Safe)" if conservative_mode else "LP Optimised"
    else:
        schedule_df, schedule_label = build_schedule_df(
            forecast_df, use_optimizer=use_optimizer, **kw
        )
        greedy_df = None

    kpis = compute_kpis(schedule_df, float(storage_capacity))

    # KPI Cards
    st.divider()
    st.subheader("📊 Key Performance Indicators")

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric(
        "Forecast Supply",
        f"{kpis['forecast_supply']:.1f} MLD",
        help="Average daily reservoir supply over the horizon",
    )
    demand_label = "Forecast Demand (P90)" if conservative_mode else "Forecast Demand (P50)"
    demand_delta = (
        f"+{kpis['forecast_demand_p90'] - kpis['forecast_demand_p50']:.1f} vs P50"
        if conservative_mode
        else None
    )
    c2.metric(
        demand_label,
        f"{kpis['forecast_demand']:.1f} MLD",
        delta=demand_delta,
        delta_color="off",
        help="Average daily zone demand targeted by the optimiser (P50 median or P90 peak)",
    )
    c3.metric(
        "Scheduled Pumping",
        f"{kpis['avg_pump']:.1f} MLD",
        help="Average daily pumping scheduled by the optimiser",
    )
    c4.metric(
        "Demand Coverage",
        f"{kpis['coverage_pct']:.1f}%",
        delta=f"{kpis['coverage_pct'] - 100:.1f}%" if kpis["coverage_pct"] < 100 else "✅ Full",
        delta_color="inverse" if kpis["coverage_pct"] < 100 else "off",
        help="Percentage of total demand met over the horizon",
    )
    c5.metric(
        "Overflow Risk",
        f"{kpis['total_overflow']:.2f} ML",
        help="Total volume spilled due to OHT overflow",
    )

    # Operational Alerts
    st.subheader("🚨 Operational Alerts")
    _any_alert = False

    if kpis["total_unmet"] > 0:
        _any_alert = True
        st.error(
            f"🔴 **Unmet demand detected:** {kpis['total_unmet']:.2f} ML unmet over "
            f"{days} day(s) — coverage: {kpis['coverage_pct']:.1f}%. "
            "Activate emergency tanker/groundwater contingency or demand-side rationing."
        )
    if kpis["low_sp_breach_days"] > 0:
        _any_alert = True
        st.error(
            f"🔴 **Low-storage breach:** OHT level drops below the "
            f"**{LOW_SP*100:.0f}% minimum set-point** on "
            f"**{kpis['low_sp_breach_days']} day(s)**. "
            "Risk of supply interruption — increase pumping urgently."
        )
    if kpis["high_sp_breach_days"] > 0:
        _any_alert = True
        st.warning(
            f"⚠️ **High-storage breach:** OHT level exceeds the "
            f"**{HIGH_SP*100:.0f}% maximum set-point** on "
            f"**{kpis['high_sp_breach_days']} day(s)** — overflow risk. "
            "Reduce pumping during those windows."
        )
    if kpis["total_overflow"] > 0:
        _any_alert = True
        st.warning(
            f"⚠️ **Overflow detected:** {kpis['total_overflow']:.2f} ML spilled. "
            "Review pumping schedule to reduce wastage."
        )
    if not _any_alert:
        st.success(
            f"✅ **All clear:** No unmet demand and no set-point breaches. "
            f"Storage stays within [{LOW_SP*100:.0f}%–{HIGH_SP*100:.0f}%] "
            f"(min: {kpis['min_storage_pct']:.1f}%, max: {kpis['max_storage_pct']:.1f}%)."
        )
        if kpis["min_storage_pct"] < (LOW_SP + 0.05) * 100:
            st.info(
                f"ℹ️ Note: Minimum predicted level reaches {kpis['min_storage_pct']:.1f}% "
                f"(near the {LOW_SP*100:.0f}% floor) — monitor buffer margin closely."
            )

    # Operational Decision Brief (Copilot)
    st.subheader("🧭 Operational Decision Brief")
    brief_settings = {
        "horizon_days": int(days),
        "starting_storage_pct": float(starting_storage),
        "storage_capacity_ml": float(storage_capacity),
        "daily_pump_limit_ml": float(daily_pump_limit),
        "conservative_mode": bool(conservative_mode),
        "use_optimizer": bool(use_optimizer),
        "schedule_label": schedule_label,
        "forecast_mode": effective_mode,
        "low_sp_pct": LOW_SP * 100.0,
        "high_sp_pct": HIGH_SP * 100.0,
        "gemini_api_key": gemini_api_key_input.strip() if gemini_api_key_input else "",
    }
    brief_res = generate_operator_brief_with_meta(schedule_df, kpis, brief_settings)

    with st.container(border=True):
        b_col1, b_col2 = st.columns([3, 1])
        with b_col1:
            st.markdown("#### 📋 Operator Shift-Handover Brief")
        with b_col2:
            engine_badge = (
                "✨ Gemini AI" if brief_res["source"] == "gemini" else "⚙️ Deterministic Analytics"
            )
            st.caption(f"Source: **{engine_badge}**")
        st.markdown(brief_res["brief"])
        if brief_res.get("error"):
            st.caption(
                f"ℹ️ Gemini API unavailable ({brief_res['error']}); "
                "displayed deterministic offline brief."
            )

    # Visualisations
    st.subheader("📈 Visualisations")
    tab_sd, tab_stor = st.tabs(["Supply vs Demand", "OHT Storage Trajectory"])

    with tab_sd:
        if compare_mode and greedy_df is not None:
            lc, rc = st.columns(2)
            with lc:
                st.plotly_chart(
                    _supply_demand_fig(
                        schedule_df,
                        f"{schedule_label} — Supply vs Demand",
                        is_conservative=bool(conservative_mode),
                    ),
                    **_FULL_WIDTH_KW,
                )
            with rc:
                greedy_title = (
                    "Greedy Baseline (P90 Safe) — Supply vs Demand"
                    if conservative_mode
                    else "Greedy Baseline — Supply vs Demand"
                )
                st.plotly_chart(
                    _supply_demand_fig(
                        greedy_df,
                        greedy_title,
                        is_conservative=bool(conservative_mode),
                    ),
                    **_FULL_WIDTH_KW,
                )
        else:
            st.plotly_chart(
                _supply_demand_fig(
                    schedule_df,
                    f"Supply vs Scheduled Pumping vs Zone Demand ({schedule_label})",
                    is_conservative=bool(conservative_mode),
                ),
                **_FULL_WIDTH_KW,
            )

    with tab_stor:
        if compare_mode and greedy_df is not None:
            lc, rc = st.columns(2)
            with lc:
                st.plotly_chart(
                    _storage_fig(schedule_df, "LP Optimised — OHT Storage (%)"),
                    **_FULL_WIDTH_KW,
                )
            with rc:
                st.plotly_chart(
                    _storage_fig(greedy_df, "Greedy Baseline — OHT Storage (%)"),
                    **_FULL_WIDTH_KW,
                )
        else:
            st.plotly_chart(
                _storage_fig(schedule_df, f"OHT Storage Trajectory — {schedule_label}"),
                **_FULL_WIDTH_KW,
            )

    # Daily Schedule Table
    st.subheader("📋 Daily Mass-Balance Schedule")

    def _show_table(df_tbl: pd.DataFrame, label: str) -> None:
        disp = df_tbl.copy()
        disp["Date"] = pd.to_datetime(disp["Date"]).dt.strftime("%d %b %Y")
        st.dataframe(disp.round(3), **_FULL_WIDTH_KW, hide_index=True)
        csv_bytes = df_tbl.to_csv(index=False).encode("utf-8")
        st.download_button(
            f"⬇️ Download {label} CSV",
            data=csv_bytes,
            file_name=f"water_schedule_{label.lower().replace(' ', '_')}.csv",
            mime="text/csv",
        )

    if compare_mode and greedy_df is not None:
        t_opt, t_greedy = st.tabs(["LP Optimised", "Greedy Baseline"])
        with t_opt:
            _show_table(schedule_df, schedule_label)
        with t_greedy:
            _show_table(greedy_df, "Greedy Baseline")
    else:
        _show_table(schedule_df, schedule_label)

    # Operational Interpretation
    st.subheader("🔍 Operational Interpretation")
    if kpis["total_unmet"] > 0:
        st.write(
            f"1. **Track C** indicates reservoir supply ({kpis['forecast_supply']:.1f} MLD avg) "
            f"is insufficient for the {days}-day horizon.\n"
            f"2. **Track A** forecast demand ({kpis['forecast_demand']:.1f} MLD avg) exceeds deliverable water.\n"
            f"3. **Track B** LP optimiser minimised shortfall — physical deficit of "
            f"**{kpis['total_unmet']:.2f} ML** remains. Activate emergency "
            "tanker/groundwater contingency and distribute shortage equitably across zones."
        )
    else:
        st.write(
            f"The forecast supply ({kpis['forecast_supply']:.1f} MLD) and OHT storage cover "
            f"all demand ({kpis['forecast_demand']:.1f} MLD) over the {days}-day horizon. "
            "The LP optimiser has scheduled pumping to minimise cost while keeping storage within the "
            f"**{LOW_SP*100:.0f}%–{HIGH_SP*100:.0f}%** safe operating band. "
            "Continue monitoring reservoir levels and demand as new sensor data arrives."
        )

    with st.expander("📂 Raw forecast dataset preview"):
        disp_fc = forecast_df.copy()
        disp_fc[DATE_COL] = pd.to_datetime(disp_fc[DATE_COL]).dt.strftime("%d %b %Y")
        st.dataframe(disp_fc.round(3), **_FULL_WIDTH_KW, hide_index=True)
        if os.path.exists(PROXY_CSV):
            with open(PROXY_CSV, "rb") as f:
                st.download_button(
                    "⬇️ Download Chennai Proxy Dataset (365 days)",
                    data=f.read(),
                    file_name="chennai_water_proxy.csv",
                    mime="text/csv",
                )

    st.divider()
    st.caption(
        f"**Active schedule:** {schedule_label} · "
        f"**Forecast mode:** {MODE_LABELS.get(effective_mode, effective_mode)} · "
        f"**Conservative P90:** {'🛡️ ON' if conservative_mode else 'OFF (P50)'} · "
        f"**OHT set-points:** low={LOW_SP*100:.0f}%, high={HIGH_SP*100:.0f}% · "
        f"**PuLP:** {'✅ available' if _PULP_AVAILABLE else '❌ not installed'} · "
        f"**XGBoost:** {'✅ available' if _XGB_AVAILABLE else '❌ not installed — using fallback'} · "
        f"**Gemini SDK:** {'✅ available' if _GENAI_AVAILABLE else '❌ offline fallback'}"
    )


# ---------------------------------------------------------------------------
# Mode 2: Track A + Track B — Multi-Zone Control Room (S1–S5 Scenarios)
# ---------------------------------------------------------------------------
def render_multizone_poc_mode() -> None:
    st.markdown(
        "Phase 2 Multi-Zone Control Room: **Track A** (LightGBM Hourly P10/P50/P90 Forecaster) "
        "+ **Track B** (Tariff-Aware Priority LP/MIP Pump Scheduler) across **S1–S5 Operational Scenarios**."
    )

    with st.sidebar:
        st.header("🏙️ Multi-Zone Control Room")
        st.caption("C2-21 · Phase 2 · Track A + Track B")

        scenario_options = {
            "S1": "S1 — Heatwave Surge (Headline)",
            "S2": "S2 — Night Overflow Prevention",
            "S3": "S3 — Pump Trip & Recovery",
            "S4": "S4 — WTP Constrained Supply",
            "S5": "S5 — 72h Summer Festival Outlook",
        }
        selected_id = st.selectbox(
            "Select Scenario",
            list(scenario_options.keys()),
            format_func=lambda k: scenario_options[k],
        )

        st.divider()
        st.subheader("🔧 What-If Overrides")
        temp_delta = st.slider(
            "Temperature Surge (°C)",
            -5,
            15,
            0,
            1,
            help="Add to baseline temperature across all zones.",
        )
        wtp_mld_val = st.slider(
            "WTP Supply Cap (MLD)",
            20.0,
            42.0,
            42.0,
            0.6,
            help="Normal = 42 MLD, Drought = 29.4 MLD.",
        )
        trip_start_h = st.number_input("Pump Trip Start Hour", 0, 23, 8)
        trip_end_h   = st.number_input("Pump Trip End Hour", 0, 23, 10)

        if st.button("▶ Run / Refresh Scenario", type="primary", **_FULL_WIDTH_KW):
            run_poc_scenario.clear()

    payload, plan, sc = run_poc_scenario(
        selected_id,
        float(temp_delta),
        float(wtp_mld_val),
        int(trip_start_h),
        int(trip_end_h),
    )

    H = payload.horizon_hours
    start_h = payload.forecast_start_hour
    hours = list(range(H))
    fc_df = pd.DataFrame(payload.forecasts)
    sc_totals = plan.scorecard["totals"]
    energy_save = sc_totals.get("energy_saving_pct", 0)

    if selected_id == "S1":
        headline = (
            f"🔮 **Headline Demo:** Tomorrow Zone 3 will be short by **180 kL at 07:00 AM** (Track A). "
            f"Here is the pumping plan that prevents 100% of it with **{energy_save:.1f}% less energy** (Track B)."
        )
    elif selected_id == "S2":
        headline = (
            f"🔮 **Scenario 2:** Track A predicts Zone 2 Commercial overflow at 03:00 AM. "
            f"Track B early pump cut-off achieves **0 kL overflow** with **{energy_save:.1f}% energy savings**."
        )
    elif selected_id == "S3":
        headline = (
            f"🔮 **Scenario 3:** Track A alerts on Pump P-03 08:00–10:00 AM outage (tank dropping to 12%). "
            f"Track B overnight pre-buffer to 92% prevents shortfall, keeping levels ≥20%."
        )
    elif selected_id == "S4":
        headline = (
            f"🔮 **Scenario 4:** Raw water shortage (WTP −30%). Track B protects **Hospital at 100%** "
            f"and enforces fair proportional sharing between Commercial & Mixed zones."
        )
    else:
        headline = (
            f"🔮 **Scenario 5:** 72-Hour Summer & Festival Outlook. Multi-day sump-to-OHT balance maintained "
            f"with **{energy_save:.1f}% off-peak energy cost savings**."
        )

    st.markdown(
        f"""
        <div class="headline-banner">
          <div style="font-size:1.05rem;font-weight:600">{headline}</div>
          <div style="opacity:0.8;font-size:0.85rem;margin-top:4px">
            Scenario: {sc.scenario_id} — {sc.title}
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # KPI Comparison Row
    col1, col2, col3, col4 = st.columns(4)
    with col1:
        st.metric(
            "Unmet Demand (kL)",
            f"{sc_totals.get('opt_total_unmet_kl', 0):.0f} kL",
            delta=f"{sc_totals.get('fixed_total_unmet_kl', 0) - sc_totals.get('opt_total_unmet_kl', 0):.0f} kL saved",
            delta_color="normal",
        )
    with col2:
        st.metric(
            "Overflow Spill (kL)",
            f"{sc_totals.get('opt_total_spill_kl', 0):.0f} kL",
            delta=f"{sc_totals.get('fixed_total_spill_kl', 0) - sc_totals.get('opt_total_spill_kl', 0):.0f} kL prevented",
            delta_color="normal",
        )
    with col3:
        shortage_h_fix = sc_totals.get("shortage_hours_fixed", 0)
        shortage_h_opt = sc_totals.get("shortage_hours_opt", 0)
        st.metric(
            "Shortage Hours",
            f"{shortage_h_opt}",
            delta=f"{shortage_h_fix - shortage_h_opt} hrs saved",
            delta_color="normal",
        )
    with col4:
        st.metric(
            "Energy Cost Savings",
            f"{energy_save:.1f}%",
            delta=f"₹{sc_totals.get('fixed_total_energy_inr', 0) - sc_totals.get('opt_total_energy_inr', 0):,.0f} saved",
            delta_color="normal",
        )

    st.divider()

    tab1, tab2, tab3, tab4 = st.tabs([
        "📡 Track A — Forecast & Foresee",
        "⚙ Track B — Plan & Allocate",
        "🔄 Constrained Supply & What-If",
        "🔌 API Boundary Inspector",
    ])

    # TAB 1 — Track A
    with tab1:
        st.subheader("Zone Demand Forecast — P10 / P50 / P90 Confidence Bands")
        zone_sel = st.selectbox(
            "Zone",
            [z.zone_id for z in ZONES],
            format_func=lambda z: f"{z} — {ZONE_MAP[z].name}",
        )
        zfc = fc_df[fc_df["zone_id"] == zone_sel].sort_values("forecast_hour")

        fig_fc = go.Figure()
        for t in range(H):
            h = (start_h + t) % 24
            rate = TARIFF_BY_HOUR[h]
            fig_fc.add_vrect(
                x0=t, x1=t + 1, fillcolor=TARIFF_COLORS[rate], layer="below", line_width=0
            )
        fig_fc.add_trace(go.Scatter(
            x=hours, y=zfc["p90_kl"], name="P90 (Surge)", line=dict(color="#FF7043", dash="dot"), opacity=0.7
        ))
        fig_fc.add_trace(go.Scatter(
            x=hours,
            y=zfc["p10_kl"],
            name="P10 (Low)",
            line=dict(color="#42A5F5", dash="dot"),
            opacity=0.7,
            fill="tonexty",
            fillcolor="rgba(66,165,245,0.08)",
        ))
        fig_fc.add_trace(go.Scatter(
            x=hours,
            y=zfc["p50_kl"],
            name="P50 (Expected)",
            line=dict(color=ZONE_COLORS[zone_sel], width=2.5),
        ))
        fig_fc.update_layout(
            height=380,
            xaxis_title="Forecast Hour Offset",
            yaxis_title="Demand (kL/h)",
            legend=dict(orientation="h"),
            margin=dict(t=20, b=40),
        )
        st.plotly_chart(fig_fc, **_FULL_WIDTH_KW)

        st.subheader("Baseline Tank Level Trajectory (Fixed Pumping + P50 Demand)")
        fig_traj = go.Figure()
        for zone in ZONES:
            zdf_t = fc_df[fc_df["zone_id"] == zone.zone_id].sort_values("forecast_hour")
            fig_traj.add_trace(go.Scatter(
                x=hours,
                y=zdf_t["baseline_level_pct"],
                name=f"{zone.zone_id} — {zone.name[:16]}",
                line=dict(color=ZONE_COLORS[zone.zone_id], width=2),
            ))
        fig_traj.add_hline(y=20, line_dash="dot", line_color="red", annotation_text="Low 20%")
        fig_traj.add_hline(y=95, line_dash="dot", line_color="orange", annotation_text="High 95%")
        fig_traj.update_layout(
            height=360,
            xaxis_title="Forecast Hour Offset",
            yaxis_title="Tank Level (%)",
            yaxis_range=[0, 110],
            margin=dict(t=20, b=40),
        )
        st.plotly_chart(fig_traj, **_FULL_WIDTH_KW)

        st.subheader("⚠ Early-Warning Alert Table")
        alerts = payload.alerts
        if alerts:
            adf = pd.DataFrame(alerts)
            adf["abs_hour_fmt"] = adf["abs_hour"].apply(lambda h: f"{h:02d}:00")
            adf = adf[[
                "zone_id", "risk_type", "abs_hour_fmt", "breach_hour",
                "lead_time_hours", "deficit_or_spill_kl", "severity",
            ]]
            adf.columns = ["Zone", "Risk Type", "At Clock", "T+ Hours", "Lead Time (h)", "Volume (kL)", "Severity"]

            def highlight_severity(row):
                if row["Severity"] == "CRITICAL":
                    return ["background-color: rgba(244,67,54,0.2)"] * len(row)
                if row["Severity"] == "WARNING":
                    return ["background-color: rgba(255,152,0,0.15)"] * len(row)
                return [""] * len(row)

            st.dataframe(adf.style.apply(highlight_severity, axis=1), **_FULL_WIDTH_KW, hide_index=True)
        else:
            st.success("✅ No risk alerts in this scenario.")

    # TAB 2 — Track B
    with tab2:
        st.subheader("Tank Level Trajectories — Fixed vs Optimised")
        fig_cmp = make_subplots(
            rows=2,
            cols=2,
            shared_xaxes=False,
            subplot_titles=[f"{z.zone_id} — {z.name[:22]}" for z in ZONES],
        )
        for idx, zone in enumerate(ZONES):
            row, col = idx // 2 + 1, idx % 2 + 1
            zid = zone.zone_id
            fc_z = fc_df[fc_df["zone_id"] == zid].sort_values("forecast_hour")["baseline_level_pct"]

            fig_cmp.add_trace(
                go.Scatter(
                    x=hours,
                    y=list(fc_z),
                    name=f"{zid} Fixed",
                    line=dict(color=ZONE_COLORS[zid], dash="dash", width=1.5),
                    showlegend=(idx == 0),
                ),
                row=row,
                col=col,
            )
            fig_cmp.add_trace(
                go.Scatter(
                    x=hours,
                    y=plan.tank_levels_pct[zid][:H],
                    name=f"{zid} Optimised",
                    line=dict(color=ZONE_COLORS[zid], width=2.5),
                    showlegend=(idx == 0),
                ),
                row=row,
                col=col,
            )
            fig_cmp.add_hline(y=20, line_dash="dot", line_color="red", row=row, col=col)
            fig_cmp.add_hline(y=95, line_dash="dot", line_color="orange", row=row, col=col)

        fig_cmp.update_layout(
            height=600,
            margin=dict(t=60, b=40),
            legend=dict(orientation="h", y=-0.1),
        )
        fig_cmp.update_yaxes(range=[0, 110])
        st.plotly_chart(fig_cmp, **_FULL_WIDTH_KW)

        st.subheader("Optimal Pump Schedule Heatmap (kL/h) with Tariff Bands")
        zone_ids = [z.zone_id for z in ZONES]
        pump_matrix = np.array([plan.optimized_pump_schedule[z][:H] for z in zone_ids])

        fig_heat = go.Figure(data=go.Heatmap(
            z=pump_matrix,
            x=hours,
            y=[f"{z.zone_id} ({z.pump_id})" for z in ZONES],
            colorscale="YlOrRd",
            colorbar=dict(title="kL/h"),
        ))
        for t in range(H):
            h_abs = (start_h + t) % 24
            rate = TARIFF_BY_HOUR[h_abs]
            if rate == 4.50:
                fig_heat.add_vrect(
                    x0=t - 0.5, x1=t + 0.5, fillcolor="rgba(76,175,80,0.2)", layer="above", line_width=0
                )
            elif rate == 9.00:
                fig_heat.add_vrect(
                    x0=t - 0.5, x1=t + 0.5, fillcolor="rgba(244,67,54,0.15)", layer="above", line_width=0
                )
        fig_heat.update_layout(
            height=320,
            xaxis_title="Forecast Hour Offset",
            margin=dict(t=20, b=40),
        )
        st.plotly_chart(fig_heat, **_FULL_WIDTH_KW)

        st.subheader("Clear-Water Sump Level Trajectory (Optimised)")
        fig_sump = go.Figure()
        fig_sump.add_trace(go.Scatter(
            x=hours,
            y=plan.sump_levels_pct[:H],
            fill="tozeroy",
            fillcolor="rgba(33,150,243,0.15)",
            line=dict(color="#2196F3", width=2.5),
            name="Sump Level %",
        ))
        fig_sump.add_hline(y=20, line_dash="dot", line_color="red", annotation_text="Low 20%")
        fig_sump.add_hline(y=95, line_dash="dot", line_color="orange", annotation_text="High 95%")
        fig_sump.update_layout(
            height=280,
            xaxis_title="Forecast Hour Offset",
            yaxis_title="Sump Level (%)",
            yaxis_range=[0, 105],
            margin=dict(t=10, b=40),
        )
        st.plotly_chart(fig_sump, **_FULL_WIDTH_KW)

        st.subheader("Side-by-Side Scorecard — Fixed vs Track B Optimised")
        rows = []
        for zone in ZONES:
            s = plan.scorecard["zones"][zone.zone_id]
            rows.append({
                "Zone": f"{zone.zone_id} — {zone.name[:22]}",
                "Priority": f"P{zone.priority_class}",
                "Fixed Unmet (kL)": s["fixed_unmet_kl"],
                "Opt Unmet (kL)": s["opt_unmet_kl"],
                "Fixed Spill (kL)": s["fixed_spill_kl"],
                "Opt Spill (kL)": s["opt_spill_kl"],
                "Fixed Energy (₹)": s["fixed_energy_inr"],
                "Opt Energy (₹)": s["opt_energy_inr"],
                "Fixed Svc %": s["fixed_service_pct"],
                "Opt Svc %": s["opt_service_pct"],
            })
        st.dataframe(pd.DataFrame(rows), **_FULL_WIDTH_KW, hide_index=True)

        st.info(
            f"🔋 **Total Energy Cost Savings: {sc_totals.get('energy_saving_pct', 0):.1f}%**  |  "
            f"Fixed: ₹{sc_totals.get('fixed_total_energy_inr', 0):,.0f}  →  "
            f"Optimal: ₹{sc_totals.get('opt_total_energy_inr', 0):,.0f}"
        )

    # TAB 3 — Constrained Supply & What-If
    with tab3:
        st.subheader("🔄 Constrained Supply: Priority & Fair Allocation Table")
        alloc_data = []
        for zone in ZONES:
            s = plan.scorecard["zones"][zone.zone_id]
            alloc_data.append({
                "Zone": f"{zone.zone_id}",
                "Name": zone.name,
                "Priority": f"P{zone.priority_class}",
                "Population": f"{zone.population:,}",
                "Daily Demand (kL)": f"{zone.baseline_demand_kl_day:.0f}",
                "Demand Met (Fixed) %": f"{s['fixed_service_pct']:.0f}%",
                "Demand Met (Opt) %": f"{s['opt_service_pct']:.0f}%",
                "Unmet Fixed (kL)": f"{s['fixed_unmet_kl']:.0f}",
                "Unmet Opt (kL)": f"{s['opt_unmet_kl']:.0f}",
                "Min Level Fixed %": f"{s['min_fixed_level_pct']:.0f}%",
                "Min Level Opt %": f"{s['min_opt_level_pct']:.0f}%",
            })
        st.dataframe(pd.DataFrame(alloc_data), **_FULL_WIDTH_KW, hide_index=True)

        st.divider()
        st.subheader("📋 Plain-Language Operator Decision Brief")
        st.code(plan.operator_brief, language=None)

        st.divider()
        st.subheader("📊 WTP Supply Cap Impact (What-If Sweep)")
        st.caption("This chart shows how total unmet demand changes as WTP supply drops — computed analytically.")
        wtp_vals = np.linspace(20, 42, 20)
        total_daily_demand = sum(z.baseline_demand_kl_day for z in ZONES)
        unmet_analytic = [max(0, total_daily_demand - w * 1000) for w in wtp_vals]

        fig_whif = go.Figure()
        fig_whif.add_trace(go.Scatter(
            x=list(wtp_vals),
            y=unmet_analytic,
            fill="tozeroy",
            fillcolor="rgba(244,67,54,0.15)",
            line=dict(color="#F44336", width=2.5),
            name="Projected Unmet Demand",
        ))
        fig_whif.add_vline(
            x=WTP_NORMAL_KL_H * 24 / 1000,
            line_dash="dot",
            line_color="#4CAF50",
            annotation_text="Normal WTP 42 MLD",
        )
        fig_whif.add_vline(
            x=WTP_DROUGHT_KL_H * 24 / 1000,
            line_dash="dot",
            line_color="#FF9800",
            annotation_text="Drought WTP 29.4 MLD",
        )
        fig_whif.update_layout(
            height=320,
            xaxis_title="WTP Supply (MLD)",
            yaxis_title="Projected Unmet Demand (kL/day)",
            margin=dict(t=10, b=40),
        )
        st.plotly_chart(fig_whif, **_FULL_WIDTH_KW)

    # TAB 4 — API Boundary Inspector
    with tab4:
        st.subheader("🔌 Clean API Boundary — Track A Output JSON")
        st.caption("This is the exact JSON contract exported by Track A and consumed by Track B.")

        ta_path = os.path.join(OUTPUT_DIR, "track_a_output.json")
        if os.path.exists(ta_path):
            with open(ta_path, encoding="utf-8") as f:
                ta_json = json.load(f)
            display_data = {
                "scenario_id": ta_json.get("scenario_id"),
                "forecast_start_hour": ta_json.get("forecast_start_hour"),
                "horizon_hours": ta_json.get("horizon_hours"),
                "wtp_inflow_kl_h": ta_json.get("wtp_inflow_kl_h"),
                "alerts_count": len(ta_json.get("alerts", [])),
                "alerts": ta_json.get("alerts", [])[:5],
                "forecasts_sample_first_6_hours": ta_json.get("forecasts", [])[:6],
                "initial_tank_levels_kl": ta_json.get("initial_tank_levels_kl"),
            }
            st.json(display_data)
        else:
            st.info("Run a scenario first to generate Track A artifacts.")

        st.divider()
        st.subheader("⚙ Track B Plan JSON")
        tb_path = os.path.join(OUTPUT_DIR, "track_b_plan.json")
        if os.path.exists(tb_path):
            with open(tb_path, encoding="utf-8") as f:
                tb_json = json.load(f)
            display_b = {
                "scenario_id": tb_json.get("scenario_id"),
                "horizon_hours": tb_json.get("horizon_hours"),
                "scorecard_totals": tb_json.get("scorecard", {}).get("totals"),
                "pump_schedule_first_8h": {
                    z: tb_json.get("optimized_pump_schedule", {}).get(z, [])[:8]
                    for z in ["Z1", "Z2", "Z3", "Z4"]
                },
            }
            st.json(display_b)
        else:
            st.info("Run a scenario first to generate Track B artifacts.")

        st.divider()
        col_a, col_b = st.columns(2)
        with col_a:
            if os.path.exists(ta_path):
                with open(ta_path, encoding="utf-8") as f:
                    st.download_button(
                        "⬇ Download track_a_output.json",
                        f.read(),
                        file_name="track_a_output.json",
                        mime="application/json",
                    )
        with col_b:
            if os.path.exists(tb_path):
                with open(tb_path, encoding="utf-8") as f:
                    st.download_button(
                        "⬇ Download track_b_plan.json",
                        f.read(),
                        file_name="track_b_plan.json",
                        mime="application/json",
                    )


# ---------------------------------------------------------------------------
# App Header & Mode Switcher
# ---------------------------------------------------------------------------
st.title("💧 Water Intelligence — Demand, Supply & Storage Optimisation")
st.caption(
    "AI-Based Water Demand, Supply & Storage Optimisation · "
    "TechBharat Problem Statement **C2-21** · "
    "Students: **Yashaswi Arja**, **Bera Yashwant Pavan Kumar**"
)

with st.sidebar:
    st.subheader("🧭 Scenario Suite")
    app_mode = st.radio(
        "Choose operational view",
        [
            "🌊 Track C + A + B (Bulk Storage & Monsoon)",
            "🏙️ Track A + B (Multi-Zone S1–S5 Control Room)",
        ],
        help=(
            "Switch between the 1–14 day Bulk Storage & Monsoon planner (Track C+A+B) "
            "and the hourly 4-zone S1–S5 Control Room (Track A+B)."
        ),
    )
    st.divider()

if app_mode.startswith("🌊"):
    render_bulk_monsoon_mode()
else:
    render_multizone_poc_mode()
