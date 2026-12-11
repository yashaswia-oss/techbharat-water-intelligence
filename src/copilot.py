"""
src/copilot.py — AI Operator Shift-Handover & Action Brief (Copilot)
AI-Based Water Demand, Supply & Storage Optimisation | TechBharat C2-21

Synthesises the multi-day mass-balance schedule, KPIs, and control settings
into a concise 3-bullet "Operator Shift-Handover Brief" covering:
  1. Pre-charging & pumping windows
  2. OHT low/high set-point breach days
  3. Shortage mitigation & contingency actions

Supports optional Google Gemini integration (``google-genai``) via
``GEMINI_API_KEY`` or an explicit API key in ``settings``, with a fast,
deterministic analytical generator as the default offline fallback.
"""

from __future__ import annotations

import os
from typing import Any

import pandas as pd

try:
    from google import genai  # type: ignore

    _GENAI_AVAILABLE = True
except ImportError:
    _GENAI_AVAILABLE = False

from src.optimizer import LOW_SP, HIGH_SP

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"


def _fmt_dates(dates: pd.Series, limit: int = 4) -> str:
    """Format a sequence of dates compactly (e.g. '01 Jan, 02 Jan')."""
    formatted = [pd.Timestamp(d).strftime("%d %b") for d in dates]
    if not formatted:
        return "none"
    if len(formatted) <= limit:
        return ", ".join(formatted)
    return f"{', '.join(formatted[:limit])} (+{len(formatted) - limit} more)"


def _build_rule_based_brief(
    df: pd.DataFrame,
    metrics: dict[str, Any],
    settings: dict[str, Any],
) -> str:
    """Generate a deterministic, data-driven 3-bullet Operator Shift-Handover Brief."""
    if df is None or len(df) == 0:
        return (
            "- **Pre-Charging Windows:** No schedule rows available for this horizon.\n"
            "- **Set-Point Envelope:** Unable to evaluate OHT levels without simulation data.\n"
            "- **Shortage Mitigation:** Verify input forecast data and rerun the optimiser."
        )

    work = df.copy()
    work["_dt"] = pd.to_datetime(work["Date"])
    low_sp_pct = float(settings.get("low_sp_pct", LOW_SP * 100.0))
    high_sp_pct = float(settings.get("high_sp_pct", HIGH_SP * 100.0))
    conservative = bool(settings.get("conservative_mode", metrics.get("conservative_mode", False)))
    horizon = int(settings.get("horizon_days", len(work)))
    pump_limit = float(settings.get("daily_pump_limit_ml", work["Scheduled Pump (ML)"].max()))

    # ── Bullet 1: Pre-charging & pumping windows ─────────────────────────────
    net_charge = work["Scheduled Pump (ML)"] - work["Zone Demand (ML)"]
    precharge_rows = work[net_charge > 0.1]
    peak_pump_val = float(work["Scheduled Pump (ML)"].max())
    avg_pump_val = float(metrics.get("avg_pump", work["Scheduled Pump (ML)"].mean()))
    high_pump_rows = work[work["Scheduled Pump (ML)"] >= max(0.9 * peak_pump_val, 0.01)]
    offpeak_rows = work[(work["_dt"].dt.dayofweek >= 5) & (work["Scheduled Pump (ML)"] >= avg_pump_val)]

    basis_tag = "P90 worst-case demand" if conservative else "P50 median demand"
    if len(precharge_rows) > 0:
        total_charge = float(net_charge[net_charge > 0.1].sum())
        precharge_msg = (
            f"Net tank pre-charging (+{total_charge:.1f} ML stored) occurs on "
            f"**{_fmt_dates(precharge_rows['_dt'])}**"
        )
    elif len(offpeak_rows) > 0:
        precharge_msg = (
            f"Off-peak weekend pumping ramps up on **{_fmt_dates(offpeak_rows['_dt'])}** "
            f"(avg {avg_pump_val:.1f} MLD)"
        )
    elif peak_pump_val > 0:
        precharge_msg = (
            f"Peak pumping ({peak_pump_val:.1f} MLD vs {pump_limit:.0f} ML cap) is scheduled on "
            f"**{_fmt_dates(high_pump_rows['_dt'])}**"
        )
    else:
        precharge_msg = "Zero pumping scheduled; zone demand is drawn from existing OHT storage"

    bullet_1 = (
        f"- **Pre-Charging & Pumping Windows ({basis_tag}):** {precharge_msg}; "
        f"average dispatch is **{avg_pump_val:.1f} MLD** across the {horizon}-day shift horizon."
    )

    # ── Bullet 2: Low / high set-point breach days ───────────────────────────
    low_breaches = work[work["OHT Storage (%)"] < (low_sp_pct - 1e-4)]
    high_breaches = work[work["OHT Storage (%)"] > (high_sp_pct + 1e-4)]
    min_idx = work["OHT Storage (%)"].idxmin()
    max_idx = work["OHT Storage (%)"].idxmax()
    min_pct = float(work.loc[min_idx, "OHT Storage (%)"])
    max_pct = float(work.loc[max_idx, "OHT Storage (%)"])
    min_date = pd.Timestamp(work.loc[min_idx, "_dt"]).strftime("%d %b")
    max_date = pd.Timestamp(work.loc[max_idx, "_dt"]).strftime("%d %b")

    breach_parts: list[str] = []
    if len(low_breaches) > 0:
        breach_parts.append(
            f"**{len(low_breaches)} low-SP (<{low_sp_pct:.0f}%) breach day(s)** "
            f"on {_fmt_dates(low_breaches['_dt'])}"
        )
    if len(high_breaches) > 0:
        breach_parts.append(
            f"**{len(high_breaches)} high-SP (>{high_sp_pct:.0f}%) breach day(s)** "
            f"on {_fmt_dates(high_breaches['_dt'])}"
        )

    if breach_parts:
        bullet_2 = (
            f"- **OHT Envelope Breaches:** {' and '.join(breach_parts)} "
            f"(trajectory spans **{min_pct:.1f}%** on {min_date} to **{max_pct:.1f}%** on {max_date})."
        )
    else:
        near_floor_note = (
            f" Tightest margin is near the {low_sp_pct:.0f}% floor — watch intake closely."
            if min_pct < low_sp_pct + 5.0
            else ""
        )
        bullet_2 = (
            f"- **OHT Envelope Status:** Zero set-point breaches — storage remains within the "
            f"**{low_sp_pct:.0f}%–{high_sp_pct:.0f}%** safe band "
            f"(min **{min_pct:.1f}%** on {min_date}, max **{max_pct:.1f}%** on {max_date}).{near_floor_note}"
        )

    # ── Bullet 3: Shortage mitigation & contingency actions ──────────────────
    total_unmet = float(metrics.get("total_unmet", work["Unmet Demand (ML)"].sum()))
    total_overflow = float(metrics.get("total_overflow", work["Overflow (ML)"].sum()))
    coverage_pct = float(metrics.get("coverage_pct", 100.0))
    unmet_rows = work[work["Unmet Demand (ML)"] > 1e-4]
    overflow_rows = work[work["Overflow (ML)"] > 1e-4]

    if total_unmet > 1e-4:
        peak_shortfall = float(unmet_rows["Unmet Demand (ML)"].max()) if len(unmet_rows) else total_unmet
        bullet_3 = (
            f"- **Shortage Mitigation Actions:** **{total_unmet:.2f} ML** total deficit "
            f"({coverage_pct:.1f}% coverage) on **{_fmt_dates(unmet_rows['_dt'])}** "
            f"(peak **{peak_shortfall:.2f} ML/day**); deploy emergency tanker/borewell supply "
            f"of ~{peak_shortfall:.1f} MLD and enforce rotational valve throttling across zones."
        )
    elif total_overflow > 1e-4:
        bullet_3 = (
            f"- **Spill & Mitigation Actions:** Full demand met (100% coverage), but "
            f"**{total_overflow:.2f} ML** overflow occurs on **{_fmt_dates(overflow_rows['_dt'])}**; "
            f"throttle upstream intake ahead of spill windows to prevent treated-water loss."
        )
    else:
        if conservative and "Demand P50 (ML)" in work.columns:
            extra_p50_buffer = float((work["Demand P90 (ML)"] - work["Demand P50 (ML)"]).sum())
            note = (
                f"P90 safety schedule provisions **{extra_p50_buffer:.1f} ML** of peak-demand "
                "contingency headroom above median P50 demand."
            )
        elif "Demand P90 (ML)" in work.columns and "Demand P50 (ML)" in work.columns:
            p90_gap = float((work["Demand P90 (ML)"] - work["Demand P50 (ML)"]).mean())
            note = (
                f"Keep ~**{p90_gap:.1f} MLD** reserve capacity or enable Conservative P90 Mode "
                "if afternoon temperatures spike."
            )
        else:
            note = "Maintain standard SCADA monitoring across intake and zone distribution valves."
        bullet_3 = (
            f"- **Shortage Mitigation & Readiness:** **100.0% demand coverage** with zero unmet "
            f"demand and zero overflow. {note}"
        )

    return "\n".join([bullet_1, bullet_2, bullet_3])


def _build_gemini_prompt(
    df: pd.DataFrame,
    metrics: dict[str, Any],
    settings: dict[str, Any],
) -> str:
    """Create a compact, structured prompt for Gemini shift-handover synthesis."""
    cols = [
        c
        for c in [
            "Date",
            "Reservoir Supply (ML)",
            "Demand P10 (ML)",
            "Demand P50 (ML)",
            "Demand P90 (ML)",
            "Zone Demand (ML)",
            "Scheduled Pump (ML)",
            "Unmet Demand (ML)",
            "OHT Storage (%)",
            "Overflow (ML)",
        ]
        if c in df.columns
    ]
    tbl = df[cols].copy()
    tbl["Date"] = pd.to_datetime(tbl["Date"]).dt.strftime("%Y-%m-%d")
    csv_preview = tbl.round(2).to_csv(index=False)

    return (
        "You are a senior municipal water operations engineer writing a shift-handover brief.\n"
        "Synthesise the simulation metrics and daily schedule below into EXACTLY 3 concise markdown bullets.\n"
        "Cover specifically:\n"
        "1. Pre-charging & pumping windows (reference exact dates and ML/MLD figures).\n"
        "2. OHT low (<20%) / high (>95%) set-point breach days and min/max tank percentage.\n"
        "3. Shortage mitigation or contingency actions.\n\n"
        "Rules: Output ONLY 3 markdown bullet points starting with '- **...:**'. "
        "Do not add headers, preambles, or disclaimers. Keep total length under 120 words.\n\n"
        f"Settings: horizon={settings.get('horizon_days')}d, "
        f"conservative_p90_mode={settings.get('conservative_mode', False)}, "
        f"schedule_type={settings.get('schedule_label', 'LP Optimised')}, "
        f"storage_capacity_ml={settings.get('storage_capacity_ml')}, "
        f"daily_pump_limit_ml={settings.get('daily_pump_limit_ml')}.\n"
        f"Metrics: {metrics}\n\n"
        f"Daily Schedule CSV:\n{csv_preview}"
    )


def generate_operator_brief_with_meta(
    df: pd.DataFrame,
    metrics: dict[str, Any],
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Generate the 3-bullet Operator Shift-Handover Brief plus provenance metadata.

    Returns
    -------
    dict with keys: ``brief`` (str), ``source`` ('gemini' | 'rule_based'),
    and ``error`` (str | None).
    """
    cfg = settings or {}
    api_key = (cfg.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY") or "").strip()

    if api_key and _GENAI_AVAILABLE:
        try:
            client = genai.Client(api_key=api_key)
            model_name = str(cfg.get("gemini_model") or DEFAULT_GEMINI_MODEL)
            prompt = _build_gemini_prompt(df, metrics, cfg)
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
            )
            text = (getattr(response, "text", None) or "").strip()
            lines = [ln.strip() for ln in text.splitlines() if ln.strip().startswith(("-", "*"))]
            if len(lines) >= 3:
                return {
                    "brief": "\n".join(lines[:3]),
                    "source": "gemini",
                    "error": None,
                }
            if text:
                return {
                    "brief": text,
                    "source": "gemini",
                    "error": None,
                }
        except Exception as exc:
            return {
                "brief": _build_rule_based_brief(df, metrics, cfg),
                "source": "rule_based",
                "error": str(exc),
            }

    return {
        "brief": _build_rule_based_brief(df, metrics, cfg),
        "source": "rule_based",
        "error": None,
    }


def generate_operator_brief(
    df: pd.DataFrame,
    metrics: dict[str, Any],
    settings: dict[str, Any] | None = None,
) -> str:
    """
    Synthesise the simulation schedule into a concise 3-bullet
    "Operator Shift-Handover Brief" (pre-charging windows, set-point breach
    days, and shortage mitigation actions).
    """
    return generate_operator_brief_with_meta(df, metrics, settings)["brief"]
