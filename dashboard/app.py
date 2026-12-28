"""CohortProof — Clinical Research Intelligence Dashboard (Streamlit).

Connects exclusively to the aggregate-only FastAPI backend (`CLINTRACE_API_URL`,
resolved from environment variable -> Streamlit secret -> `http://127.0.0.1:8000`).

Endpoints consumed:
- `GET /health`
- `GET /privacy/policy`
- `GET /research/metformin-hba1c`
- `GET /provenance`
- `GET /aggregate/diagnoses`
- `GET /aggregate/medications`
- `GET /aggregate/labs`
- `POST /demo/run-sample-pipeline` (empty request body, synthetic dataset only)

Never accesses DuckDB directly, never reads local CSVs/staging/clean DBs/ledger
files/secrets, never hardcodes real-data metrics, and never exposes patient-level data.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

# Ensure project root is importable when launched via `streamlit run dashboard/app.py`.
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import streamlit as st

from dashboard.charts import (
    PLOTLY_CHART_CONFIG,
    build_aggregate_bar_chart,
    build_ingestion_volume_chart,
    build_lab_iqr_chart,
    build_quality_actions_chart,
)
from dashboard.data_loader import (
    ApiResult,
    CohortProofApiClient,
    DashboardSnapshot,
    format_int,
    friendly_backend_mode,
    friendly_config_source_label,
    load_dashboard_snapshot,
    normalize_api_base_url,
    provenance_overall_status,
    resolve_api_base_url,
    safe_get,
)
from dashboard.theme import (
    CLINTRACE_CSS,
    LOGO_MARK_PATH,
    badge_html,
    callout_html,
    esc,
    fingerprint_copy_component_html,
    kpi_card_html,
    load_logo_svg,
    page_header_html,
    render_table_html,
    static_architecture_diagram_html,
    status_tone,
    verification_chain_html,
)

NAV_ITEMS = (
    "Overview",
    "Data Pipeline",
    "Data Quality",
    "Privacy Center",
    "Research Explorer",
    "Provenance Ledger",
)

STAGE_DESCRIPTIONS: dict[str, tuple[str, str]] = {
    "ingestion": (
        "01 / Ingestion",
        "CSV schema validation, patient FK verification, exact duplicate removal, and safe rejection logging.",
    ),
    "normalization": (
        "02 / Normalization",
        "Literal calendar-date standardization, RxNorm generic mapping, unit-aware lab rules, and anomaly flags.",
    ),
    "privacy": (
        "03 / Privacy Engine",
        "HMAC-SHA256 stable pseudonymization, direct-identifier stripping, free-text drop, and leak verification.",
    ),
    "research": (
        "04 / Research Query",
        "Parameterized 5-CTE cohort SQL cross-checked by an independent pure-Python evaluator on clean DB only.",
    ),
}

PROVENANCE_SECTION_BY_STAGE = {
    "ingestion": "ingestion_summary",
    "normalization": "normalization_summary",
    "privacy": "privacy_summary",
    "research": "research_verification",
}


@st.cache_data(ttl=60, show_spinner=False)
def _cached_snapshot(api_base_url: str, api_source: str, cache_nonce: int) -> DashboardSnapshot:
    # `cache_nonce` is part of the cache key so manual refreshes and completed demo
    # runs deterministically bypass the 60s cache window without dropping caching overall.
    _ = cache_nonce
    return load_dashboard_snapshot(api_base_url=api_base_url, api_source=api_source)


@st.cache_data(ttl=30, show_spinner=False)
def _cached_aggregate_diagnoses(
    api_base_url: str,
    code: str,
    search: str,
    limit: int,
    cache_nonce: int,
) -> ApiResult:
    _ = cache_nonce
    return CohortProofApiClient(api_base_url).get_diagnoses(code=code, search=search, limit=limit)


@st.cache_data(ttl=30, show_spinner=False)
def _cached_aggregate_medications(
    api_base_url: str,
    code: str,
    search: str,
    limit: int,
    cache_nonce: int,
) -> ApiResult:
    _ = cache_nonce
    return CohortProofApiClient(api_base_url).get_medications(code=code, search=search, limit=limit)


@st.cache_data(ttl=30, show_spinner=False)
def _cached_aggregate_labs(
    api_base_url: str,
    code: str,
    unit: str,
    gt: float | None,
    limit: int,
    cache_nonce: int,
) -> ApiResult:
    _ = cache_nonce
    return CohortProofApiClient(api_base_url).get_labs(code=code, unit=unit, gt=gt, limit=limit)


def _invalidate_api_cache() -> None:
    st.session_state["ct_cache_nonce"] = int(st.session_state.get("ct_cache_nonce", 0)) + 1
    _cached_snapshot.clear()
    _cached_aggregate_diagnoses.clear()
    _cached_aggregate_medications.clear()
    _cached_aggregate_labs.clear()


def _stage_css_class(status: str) -> str:
    val = status.upper()
    if val == "SUCCESS":
        return "ct-stage-ok"
    if val in {"PARTIAL", "WARNING"}:
        return "ct-stage-warn"
    if val in {"FAILED", "MALFORMED"}:
        return "ct-stage-fail"
    return "ct-stage-na"


def _stage_summary_lines(stage: str, prov_data: dict[str, Any]) -> str:
    sec = safe_get(prov_data, PROVENANCE_SECTION_BY_STAGE[stage], default={})
    if stage == "ingestion":
        return (
            f"Read: {format_int(sec.get('total_rows_read'))}<br>"
            f"Accepted: {format_int(sec.get('total_rows_accepted'))}<br>"
            f"Rejected: {format_int(sec.get('total_rows_rejected'))}"
        )
    if stage == "normalization":
        return (
            f"Input: {format_int(sec.get('total_rows_in'))}<br>"
            f"Output: {format_int(sec.get('total_rows_out'))}<br>"
            f"Rejected: {format_int(sec.get('total_rows_rejected'))}"
        )
    if stage == "privacy":
        return (
            f"Pseudonymized: {format_int(sec.get('patients_pseudonymized'))}<br>"
            f"Duplicate IDs: {format_int(sec.get('duplicate_pseudonyms_found'))}<br>"
            f"Policy: ≥ {format_int(sec.get('min_cohort_size_policy'))} patients"
        )
    if sec.get("suppressed") is True:
        return (
            f"Result: SUPPRESSED (&lt; {format_int(sec.get('min_cohort_size'))})<br>"
            f"SQL/Python agree: {esc(sec.get('methods_agreed'))}"
        )
    return (
        f"Qualifying: {format_int(sec.get('qualifying_patient_count'))}<br>"
        f"SQL/Python agree: {esc(sec.get('methods_agreed'))}<br>"
        f"Threshold: ≥ {format_int(sec.get('min_cohort_size'))} patients"
    )


def _backend_status_label(health: ApiResult) -> tuple[str, str, str]:
    """Return `(short_label, dot_hex, badge_tone)` for the active backend state."""
    if health.status == "OK":
        return "ONLINE", "#2DD4BF", "teal"
    if health.status == "INVALID_CONFIG":
        return "CONFIG ERROR", "#EF4444", "red"
    if health.is_cold_start_hint:
        return "WAKING UP", "#F59E0B", "amber"
    if health.status == "TIMEOUT":
        return "TIMEOUT", "#F59E0B", "amber"
    if health.status == "RATE_LIMITED":
        return "RATE LIMITED", "#F59E0B", "amber"
    if health.status == "UNAVAILABLE":
        return "OFFLINE", "#F59E0B", "amber"
    return "ERROR", "#EF4444", "red"


def _render_api_banner(api_result: ApiResult, context: str) -> None:
    if api_result.status == "SUPPRESSED":
        st.markdown(
            callout_html(
                "Cohort suppressed under privacy policy",
                api_result.error_message or "Matching cohort is below the minimum threshold.",
                tone="amber",
            ),
            unsafe_allow_html=True,
        )
    elif api_result.status == "INVALID_PARAMS":
        st.markdown(
            callout_html(
                "Invalid query parameters",
                api_result.error_message or "Adjust query filters and retry.",
                tone="amber",
            ),
            unsafe_allow_html=True,
        )
    elif api_result.status == "RATE_LIMITED":
        st.markdown(
            callout_html(
                f"{context} rate limited (HTTP 429)",
                api_result.error_message or "Too many requests. Wait briefly and retry.",
                tone="amber",
            ),
            unsafe_allow_html=True,
        )
    elif api_result.status == "BUSY":
        st.markdown(
            callout_html(
                f"{context} busy (HTTP 409)",
                api_result.error_message or "Another run is already active. Please retry shortly.",
                tone="amber",
            ),
            unsafe_allow_html=True,
        )
    elif api_result.status == "INVALID_CONFIG":
        st.markdown(
            callout_html(
                "Backend configuration invalid",
                api_result.error_message or "Set a valid http:// or https:// URL in Connection Settings.",
                tone="red",
            ),
            unsafe_allow_html=True,
        )
    elif api_result.status == "TIMEOUT":
        title = f"{context} waking up / timed out" if api_result.is_cold_start_hint else f"{context} timed out"
        st.markdown(
            callout_html(
                title,
                api_result.error_message or "The backend did not respond before the deadline.",
                tone="amber",
            ),
            unsafe_allow_html=True,
        )
    elif api_result.is_cold_start_hint:
        st.markdown(
            callout_html(
                f"{context} waking up or unreachable",
                api_result.error_message or "Free-tier backends may take a moment to resume. Click Retry Connection.",
                tone="amber",
            ),
            unsafe_allow_html=True,
        )
    else:
        st.markdown(
            callout_html(
                f"{context} unavailable",
                api_result.error_message or "Unable to reach the CohortProof API. Click Retry Connection.",
                tone="red" if api_result.status == "ERROR" else "amber",
            ),
            unsafe_allow_html=True,
        )


def _render_pipeline_strip(prov: ApiResult) -> None:
    prov_ok = prov.status == "OK" and isinstance(prov.data, dict)
    prov_data = prov.data if prov_ok else {}
    cards = []
    for stage in ("ingestion", "normalization", "privacy", "research"):
        kicker, _ = STAGE_DESCRIPTIONS[stage]
        if not prov_ok or prov_data is None:
            st_val = "UNAVAILABLE"
            metric_html = "No validated /provenance evidence"
        else:
            st_val = str(safe_get(prov_data, PROVENANCE_SECTION_BY_STAGE[stage], "stage_status", default="UNAVAILABLE"))
            metric_html = _stage_summary_lines(stage, prov_data)
        cards.append(
            f'<div class="ct-stage {_stage_css_class(st_val)}">'
            f'<div class="ct-stage-num">{esc(kicker)}</div>'
            f'<div class="ct-stage-title">{esc(stage.title())}</div>'
            f'{badge_html(st_val, status_tone(st_val))}'
            f'<div class="ct-stage-metric">{metric_html}</div>'
            "</div>"
        )
    st.markdown(f'<div class="ct-pipeline-grid">{"".join(cards)}</div>', unsafe_allow_html=True)


def _render_sidebar(
    snapshot: DashboardSnapshot,
    active_url: str,
    active_source: str,
    configured_url: str,
) -> tuple[str, bool, str, bool]:
    with st.sidebar:
        logo_svg = load_logo_svg("dark")
        st.markdown(
            '<div class="ct-brand">'
            f'<div class="ct-brand-logo">{logo_svg}</div>'
            '<div class="ct-brand-sub">Clinical Provenance &amp; Research</div>'
            "</div>",
            unsafe_allow_html=True,
        )
        st.markdown('<div class="ct-nav-label">Workspace</div>', unsafe_allow_html=True)
        page = st.radio(
            "Navigation",
            NAV_ITEMS,
            label_visibility="collapsed",
            key="ct_nav_page",
        )

        st.markdown('<div class="ct-nav-label">Live Backend</div>', unsafe_allow_html=True)
        prov_status = provenance_overall_status(snapshot.provenance)
        prov_color = (
            "#2DD4BF" if prov_status == "SUCCESS"
            else ("#F59E0B" if prov_status == "PARTIAL" else "#EF4444")
        )
        api_lbl, api_color, _ = _backend_status_label(snapshot.health)
        st.markdown(
            '<div style="padding:0.25rem 0.25rem 0.65rem 0.25rem;">'
            f'<div class="ct-side-row"><span><span class="ct-side-dot" style="background:{api_color}"></span>Query API</span>'
            f'<span class="ct-mono">{esc(api_lbl)}</span></div>'
            f'<div class="ct-side-row"><span><span class="ct-side-dot" style="background:{prov_color}"></span>Provenance</span>'
            f'<span class="ct-mono">{esc(prov_status)}</span></div>'
            f'<div class="ct-side-row"><span>Mode</span>'
            f'<span class="ct-mono">{esc(snapshot.backend_mode)}</span></div>'
            "</div>",
            unsafe_allow_html=True,
        )

        btn_label = "Refresh Live Data" if snapshot.health.status == "OK" else "Retry Connection"
        refresh_clicked = st.button(btn_label, key="ct_refresh_btn")

        reset_clicked = False
        new_custom_url = ""
        with st.expander("Connection Settings", expanded=False):
            st.markdown(
                f'<div style="font-size:0.75rem;color:#CBD5E1;margin-bottom:0.45rem;">'
                f'<strong>Source:</strong> {esc(friendly_config_source_label(active_source))}<br>'
                f'<strong>Mode:</strong> {esc(friendly_backend_mode(active_url))}'
                "</div>",
                unsafe_allow_html=True,
            )
            new_custom_url = st.text_input(
                "Override API URL (optional)",
                value=st.session_state.get("ct_custom_api_url", ""),
                placeholder=configured_url or "https://your-backend.example.com",
                key="ct_custom_api_url_input",
            )
            if st.session_state.get("ct_custom_api_url"):
                reset_clicked = st.button("Reset to configured URL", key="ct_reset_api_url")

        version = safe_get(snapshot.provenance.data, "pipeline_version") or safe_get(
            snapshot.health.data, "pipeline_version", default="—"
        )
        schema_ver = safe_get(snapshot.provenance.data, "schema_version", default="—")
        st.markdown(
            '<div class="ct-side-footer">'
            f'Pipeline <span class="ct-mono">v{esc(version)}</span> · '
            f'Ledger <span class="ct-mono">v{esc(schema_ver)}</span><br>'
            "Aggregate-only · Pseudonymized<br>"
            "No patient-level records exposed."
            "</div>",
            unsafe_allow_html=True,
        )
    return page, refresh_clicked, new_custom_url.strip(), reset_clicked


def _render_demo_section(snapshot: DashboardSnapshot) -> None:
    """Controlled live synthetic pipeline demo invoking `POST /demo/run-sample-pipeline`."""
    st.markdown('<div class="ct-section-label">Interactive Pipeline Verification</div>', unsafe_allow_html=True)
    is_running = bool(st.session_state.get("ct_demo_running", False))
    api_ready = snapshot.health.status == "OK"

    st.markdown(
        '<div class="ct-demo-card">'
        '<div class="ct-demo-header">'
        '<span class="ct-demo-title">Run Synthetic Pipeline Demo</span>'
        f'{badge_html("ISOLATED CHILD PROCESS · NO UPLOADS", "slate")}'
        "</div>"
        '<p class="ct-demo-desc">'
        "Executes a fixed, fictional four-CSV dataset through all five real CohortProof stages "
        "(ingestion, normalization, HMAC-SHA256 privacy minimization with an ephemeral in-memory key, "
        "SQL + Python research verification, and provenance ledger generation). "
        "This never modifies the reference database, never accepts arbitrary uploads or SQL, and contains no real patient data."
        "</p>"
        "</div>",
        unsafe_allow_html=True,
    )

    col_btn, col_info = st.columns([1.0, 2.2])
    with col_btn:
        trigger_clicked = st.button(
            "Running synthetic pipeline…" if is_running else "Run Synthetic Pipeline Demo",
            key="ct_run_demo_btn",
            type="primary",
            disabled=(is_running or not api_ready),
        )
    with col_info:
        if not api_ready:
            st.markdown(
                '<div style="font-size:0.80rem;color:#64748B;padding-top:0.5rem;">'
                "Connect to the backend API first to run the live synthetic demonstration."
                "</div>",
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<div style="font-size:0.80rem;color:#64748B;padding-top:0.5rem;">'
                "Fixed synthetic cohort · Ephemeral key · Empty POST payload · Isolated from reference result."
                "</div>",
                unsafe_allow_html=True,
            )

    if trigger_clicked and api_ready and not is_running:
        st.session_state["ct_demo_running"] = True
        st.session_state["ct_demo_error"] = None
        try:
            with st.spinner("Executing all five CohortProof stages on the fixed synthetic cohort…"):
                demo_res = CohortProofApiClient(snapshot.api_base_url).run_sample_demo()
            if demo_res.status == "OK" and demo_res.data:
                st.session_state["ct_demo_result"] = demo_res.data
                st.session_state["ct_demo_error"] = None
                _invalidate_api_cache()
                st.rerun()
            else:
                st.session_state["ct_demo_error"] = demo_res
        finally:
            st.session_state["ct_demo_running"] = False

    demo_err: ApiResult | None = st.session_state.get("ct_demo_error")
    if isinstance(demo_err, ApiResult):
        _render_api_banner(demo_err, "Synthetic pipeline demo")

    demo_data: dict[str, Any] | None = st.session_state.get("ct_demo_result")
    if isinstance(demo_data, dict):
        rr = demo_data.get("research_result") or {}
        ing = demo_data.get("ingestion_summary") or {}
        norm = demo_data.get("normalization_summary") or {}
        priv = demo_data.get("privacy_summary") or {}
        reconc = priv.get("table_reconciliation") or []
        all_matched = bool(reconc) and all(r.get("matched") is True for r in reconc)
        suppressed = bool(rr.get("suppressed"))
        count_display = (
            f"SUPPRESSED (< {format_int(rr.get('min_cohort_size'))})"
            if suppressed
            else format_int(rr.get("qualifying_patient_count"))
        )
        duration = demo_data.get("duration_seconds")
        duration_txt = f"{duration:.2f}s" if isinstance(duration, (int, float)) else "—"

        status_str = str(demo_data.get("status", "UNKNOWN"))
        st.markdown(
            '<div class="ct-demo-result">'
            '<div style="display:flex;justify-content:space-between;align-items:center;gap:0.5rem;flex-wrap:wrap;">'
            f'<div style="display:flex;gap:0.4rem;flex-wrap:wrap;align-items:center;">'
            f'{badge_html("SYNTHETIC DEMO RUN", "slate")}'
            f'{badge_html("NOT REFERENCE DATASET", "amber")}'
            f'{badge_html(status_str, status_tone(status_str))}'
            "</div>"
            f'<span class="ct-mono" style="font-size:0.75rem;color:#475569;">Duration: {esc(duration_txt)} · Key: {esc(demo_data.get("privacy_key_source", "—"))}</span>'
            "</div>"
            '<div class="ct-demo-grid">'
            '<div class="ct-demo-metric">'
            '<div class="ct-demo-metric-lbl">Synthetic Ingestion</div>'
            f'<div class="ct-demo-metric-val">{esc(format_int(ing.get("total_rows_accepted")))} / {esc(format_int(ing.get("total_rows_read")))}</div>'
            f'<div class="ct-demo-metric-sub">{esc(format_int(ing.get("total_rows_rejected")))} rejected · conserved: {esc(ing.get("conservation_checks_passed"))}</div>'
            "</div>"
            '<div class="ct-demo-metric">'
            '<div class="ct-demo-metric-lbl">Normalization</div>'
            f'<div class="ct-demo-metric-val">{esc(format_int(norm.get("total_rows_out")))} rows</div>'
            f'<div class="ct-demo-metric-sub">STOP nulled: {esc(format_int(norm.get("invalid_medication_stop_nulled_rows")))} · Globulin flagged: {esc(format_int(norm.get("globulin_ambiguous_unit_flagged_rows")))}</div>'
            "</div>"
            '<div class="ct-demo-metric">'
            '<div class="ct-demo-metric-lbl">Privacy Gate</div>'
            f'<div class="ct-demo-metric-val">{esc(format_int(priv.get("patients_pseudonymized")))} patients</div>'
            f'<div class="ct-demo-metric-sub">Dupes: {esc(format_int(priv.get("duplicate_pseudonyms_found")))} · Reconciled: {esc("YES" if all_matched else "NO")}</div>'
            "</div>"
            '<div class="ct-demo-metric">'
            '<div class="ct-demo-metric-lbl">Synthetic Research</div>'
            f'<div class="ct-demo-metric-val">{esc(count_display)}</div>'
            f'<div class="ct-demo-metric-sub">SQL = Python: {esc(rr.get("methods_agreed"))} · ≥ {esc(format_int(rr.get("min_cohort_size")))}</div>'
            "</div>"
            "</div>"
            "</div>",
            unsafe_allow_html=True,
        )


def _parse_optional_finite_float(raw: str) -> tuple[float | None, str | None]:
    """Parse an optional numeric filter string, rejecting NaN and +/- Infinity."""
    text = raw.strip()
    if text == "":
        return None, None
    try:
        val = float(text)
    except ValueError:
        return None, "Value > must be a finite number."
    if not math.isfinite(val):
        return None, "Value > must be a finite number (NaN and Infinity are not allowed)."
    return val, None


def _render_overview(snapshot: DashboardSnapshot) -> None:
    prov = snapshot.provenance
    data = prov.data if prov.status == "OK" and isinstance(prov.data, dict) else None

    overall = provenance_overall_status(prov)
    schema_ver = safe_get(data, "schema_version")
    min_cs = safe_get(snapshot.health.data, "min_cohort_size") or safe_get(
        data, "non_secret_config", "min_cohort_size"
    )
    api_lbl, _, api_tone = _backend_status_label(snapshot.health)

    meta_badges = [
        badge_html(
            f"PROVENANCE: {overall}",
            "teal-dark" if overall == "SUCCESS" else ("amber" if overall == "PARTIAL" else "red"),
        ),
        badge_html(
            f"API: {api_lbl}",
            "teal-dark" if api_tone == "teal" else ("amber" if api_tone == "amber" else "red"),
        ),
        badge_html("PSEUDONYMIZED · NOT ANONYMOUS", "navy-ghost"),
    ]
    if schema_ver:
        meta_badges.append(badge_html(f"LEDGER v{schema_ver}", "navy-ghost"))
    if min_cs is not None:
        meta_badges.append(badge_html(f"SUPPRESSION ≥ {min_cs}", "navy-ghost"))

    chain_nodes = []
    for stage_key, label, fallback_sub in (
        ("ingestion", "Source Intake", "CSV schema & FK"),
        ("normalization", "Normalization", "Dates & units"),
        ("privacy", "Privacy Gate", "HMAC-SHA256"),
        ("research", "Verified Claim", "SQL = Python"),
    ):
        if not data:
            chain_nodes.append((label, "Unavailable", "na"))
        else:
            st_raw = str(safe_get(data, PROVENANCE_SECTION_BY_STAGE[stage_key], "stage_status", default="UNAVAILABLE"))
            tone_k = "ok" if st_raw == "SUCCESS" else ("fail" if st_raw in {"FAILED", "MALFORMED"} else "na")
            if stage_key == "research" and safe_get(data, "research_verification", "suppressed") is True and st_raw == "SUCCESS":
                tone_k = "warn"
                sub = "Suppressed (< min)"
            else:
                sub = fallback_sub if st_raw == "SUCCESS" else st_raw.title()
            chain_nodes.append((label, sub, tone_k))

    st.markdown(
        '<div class="ct-hero">'
        '<div class="ct-hero-kicker">CohortProof · Clinical Data &amp; Provenance Platform</div>'
        '<h1 class="ct-hero-title">Every cohort. Every transformation.<br>Every claim — traceable.</h1>'
        '<p class="ct-hero-sub">'
        "Aggregate-only clinical research console backed exclusively by the FastAPI service, "
        "a SHA-256 verified public provenance endpoint, and an isolated synthetic pipeline demo."
        "</p>"
        f'<div class="ct-hero-meta">{"".join(meta_badges)}</div>'
        f"{verification_chain_html(chain_nodes)}"
        "</div>",
        unsafe_allow_html=True,
    )

    fetched_short = snapshot.fetched_at_utc.replace("T", " ").replace("+00:00", " UTC")
    st.markdown(
        '<div class="ct-fresh-row">'
        f'<span>{badge_html("API SNAPSHOT", "teal" if snapshot.health.status == "OK" else "slate")} '
        f'<span style="margin-left:0.4rem;">Fetched: {esc(fetched_short)} (up to 60s cache) · {esc(snapshot.backend_mode)}</span></span>'
        "<span>Reference dataset served read-only · Zero patient-level data exposed</span>"
        "</div>",
        unsafe_allow_html=True,
    )

    if snapshot.health.status != "OK":
        _render_api_banner(snapshot.health, "Query API")
    elif prov.status != "OK":
        _render_api_banner(prov, "Provenance endpoint")
    elif overall == "FAILED":
        failed_stage = safe_get(data, "failed_stage", default="unknown")
        err_cat = safe_get(data, "safe_error_category", default="STAGE_FAILED")
        st.markdown(
            callout_html(
                f"Pipeline failure detected at '{failed_stage}'",
                f"Safe error category: {err_cat}. Downstream results may be incomplete.",
                tone="red",
            ),
            unsafe_allow_html=True,
        )
    elif overall == "PARTIAL":
        st.markdown(
            callout_html(
                "Partial provenance",
                "Core stages succeeded, but one or more required SHA-256 artifact fingerprints are unavailable.",
                tone="amber",
            ),
            unsafe_allow_html=True,
        )

    # Evidence KPIs — strictly from live GET /provenance.
    rows_read = safe_get(data, "ingestion_summary", "total_rows_read")
    rows_acc = safe_get(data, "ingestion_summary", "total_rows_accepted")
    rows_rej = safe_get(data, "ingestion_summary", "total_rows_rejected")
    patients = safe_get(data, "privacy_summary", "patients_pseudonymized")
    completed = safe_get(data, "completed_stages", default=[])
    acc_pct = (
        f"{(rows_acc / rows_read) * 100:.2f}% acceptance rate"
        if isinstance(rows_read, int) and isinstance(rows_acc, int) and rows_read > 0
        else ("No ingested rows" if data else "Awaiting /provenance")
    )

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.markdown(
            kpi_card_html("Source Records Read", format_int(rows_read), acc_pct, "navy", index="01"),
            unsafe_allow_html=True,
        )
    with c2:
        st.markdown(
            kpi_card_html(
                "Records Rejected",
                format_int(rows_rej),
                "Logged with reason codes; zero silent drops" if rows_rej is not None else "Awaiting /provenance",
                "amber" if isinstance(rows_rej, int) and rows_rej > 0 else "teal",
                index="02",
            ),
            unsafe_allow_html=True,
        )
    with c3:
        st.markdown(
            kpi_card_html(
                "Pseudonymized Cohort",
                format_int(patients),
                "HMAC-SHA256 stable tokens (not anonymous)" if patients is not None else "Awaiting /provenance",
                "teal",
                index="03",
            ),
            unsafe_allow_html=True,
        )
    with c4:
        st.markdown(
            kpi_card_html(
                "Verified Stages",
                f"{len(completed)} / 4" if data else "—",
                f"Overall: {overall}",
                "teal" if overall == "SUCCESS" else ("amber" if overall == "PARTIAL" else "red"),
                index="04",
            ),
            unsafe_allow_html=True,
        )

    st.markdown('<div class="ct-section-label">Pipeline Lineage</div>', unsafe_allow_html=True)
    _render_pipeline_strip(prov)

    # Interactive synthetic demo directly accessible on Overview.
    _render_demo_section(snapshot)

    # Research spotlight + Trust & Traceability
    left, right = st.columns([1.25, 1.0])
    with left:
        st.markdown('<div class="ct-section-label">Primary Research Query (Reference Dataset)</div>', unsafe_allow_html=True)
        res = snapshot.research
        if res.status == "OK" and res.data:
            q_cnt = res.data.get("qualifying_patient_count")
            agreed = res.data.get("verification_agreed")
            codes = res.data.get("clinical_codes") or {}
            codes_html = " ".join(badge_html(f"{k}: {v}", "slate") for k, v in codes.items())
            st.markdown(
                '<div class="ct-proof-card">'
                '<div class="ct-proof-grid">'
                '<div class="ct-proof-left">'
                '<div class="ct-proof-caption">Qualifying Cohort</div>'
                f'<div class="ct-research-num">{esc(format_int(q_cnt))}</div>'
                f'{badge_html("SQL = PYTHON" if agreed else "UNVERIFIED", "teal" if agreed else "amber")}'
                "</div>"
                '<div class="ct-proof-right">'
                f'<div style="display:flex;gap:0.4rem;flex-wrap:wrap;margin-bottom:0.4rem;">{badge_html("LIVE API", "teal")}{badge_html(f"THRESHOLD ≥ {res.data.get("min_cohort_size")}", "slate")}</div>'
                f'<div class="ct-research-q" style="margin:0.2rem 0 0.65rem 0;font-size:0.95rem;">{esc(res.data.get("research_question", ""))}</div>'
                f'<div style="display:flex;gap:0.35rem;flex-wrap:wrap;">{codes_html}</div>'
                "</div>"
                "</div>"
                f'<div class="ct-proof-foot"><span>{esc(res.data.get("observational_disclaimer", ""))}</span><span class="ct-mono">OBSERVATIONAL ONLY</span></div>'
                "</div>",
                unsafe_allow_html=True,
            )
        elif res.status == "SUPPRESSED":
            st.markdown(
                '<div class="ct-proof-card ct-proof-card-warn">'
                '<div class="ct-proof-grid">'
                '<div class="ct-proof-left">'
                '<div class="ct-proof-caption">Disclosure State</div>'
                '<div class="ct-research-num" style="font-size:1.45rem;color:#B45309;">WITHHELD</div>'
                f'{badge_html("HTTP 403", "amber")}'
                "</div>"
                '<div class="ct-proof-right">'
                f'{badge_html("COHORT SUPPRESSED", "amber")}'
                '<div class="ct-research-q" style="font-size:0.95rem;margin-top:0.45rem;">Result withheld by minimum cohort threshold policy.</div>'
                f'<div style="font-size:0.83rem;color:#78350F;">{esc(res.error_message)}</div>'
                "</div></div></div>",
                unsafe_allow_html=True,
            )
        else:
            _render_api_banner(res, "Research endpoint")

    with right:
        st.markdown('<div class="ct-section-label">Trust &amp; Traceability</div>', unsafe_allow_html=True)
        priv = safe_get(data, "privacy_summary", default={}) if data else {}
        src_fp = safe_get(data, "fingerprints", "source_dataset_sha256")
        out_fp = safe_get(data, "fingerprints", "output_artifacts_sha256", "clean_database")
        checks_rows = [
            (
                "Direct identifiers stripped",
                badge_html(
                    f"{priv.get('direct_identifier_columns_excluded_count')} cols"
                    if priv.get("direct_identifier_columns_excluded_count") is not None
                    else "—",
                    "teal" if priv.get("schema_leakage_passed") else "slate",
                ),
            ),
            (
                "Value &amp; secret leak scan",
                badge_html(
                    "PASSED" if (priv.get("value_leakage_passed") and priv.get("secret_leakage_passed")) else "UNVERIFIED",
                    "teal" if (priv.get("value_leakage_passed") and priv.get("secret_leakage_passed")) else "slate",
                ),
            ),
            (
                "Source dataset SHA-256",
                badge_html(
                    f"{src_fp[:12]}…" if isinstance(src_fp, str) else "MISSING",
                    "teal" if src_fp else "amber",
                ),
            ),
            (
                "Clean database SHA-256",
                badge_html(
                    f"{out_fp[:12]}…" if isinstance(out_fp, str) else "MISSING",
                    "teal" if out_fp else "amber",
                ),
            ),
            ("Arbitrary CSV upload / SQL", badge_html("DISABLED", "slate")),
        ]
        html_rows = "".join(
            f'<div class="ct-hash-row"><span class="ct-hash-key">{lbl}</span><span>{val}</span></div>'
            for lbl, val in checks_rows
        )
        st.markdown(f'<div class="ct-card">{html_rows}</div>', unsafe_allow_html=True)


def _render_pipeline(snapshot: DashboardSnapshot) -> None:
    st.markdown(
        page_header_html(
            "Execution Lineage",
            "Data Pipeline",
            "Verified stage-by-stage state from GET /provenance alongside the system architecture.",
        ),
        unsafe_allow_html=True,
    )
    st.markdown(static_architecture_diagram_html(), unsafe_allow_html=True)

    prov = snapshot.provenance
    if prov.status != "OK" or not isinstance(prov.data, dict):
        _render_api_banner(prov, "Provenance endpoint")
        return

    data = prov.data
    _render_pipeline_strip(prov)

    failed_stage = data.get("failed_stage")
    err_cat = data.get("safe_error_category")
    if failed_stage:
        st.markdown(
            callout_html(
                f"Failed stage: {failed_stage}",
                f"Safe error category: {err_cat}. Downstream stages are withheld from claiming success.",
                tone="red",
            ),
            unsafe_allow_html=True,
        )
    elif err_cat:
        st.markdown(
            callout_html("Incomplete provenance", f"Reason: {err_cat}.", tone="amber"),
            unsafe_allow_html=True,
        )

    st.markdown('<div class="ct-section-label">Stage Details &amp; Validation</div>', unsafe_allow_html=True)
    for stage in ("ingestion", "normalization", "privacy", "research"):
        kicker, desc = STAGE_DESCRIPTIONS[stage]
        sec = safe_get(data, PROVENANCE_SECTION_BY_STAGE[stage], default={})
        st_val = str(sec.get("stage_status", "UNAVAILABLE"))
        if stage == "ingestion":
            details = [
                f"Conservation checks passed: {sec.get('conservation_checks_passed', '—')}",
                f"Total read / accepted / rejected: {format_int(sec.get('total_rows_read'))} / {format_int(sec.get('total_rows_accepted'))} / {format_int(sec.get('total_rows_rejected'))}",
            ]
        elif stage == "normalization":
            details = [
                f"Conservation checks passed: {sec.get('conservation_checks_passed', '—')}",
                f"Rows in / out / rejected: {format_int(sec.get('total_rows_in'))} / {format_int(sec.get('total_rows_out'))} / {format_int(sec.get('total_rows_rejected'))}",
            ]
        elif stage == "privacy":
            details = [
                f"Classification: {sec.get('classification', '—')} (is_anonymized={sec.get('is_anonymized', '—')})",
                f"Algorithm: {sec.get('pseudonym_algorithm', '—')} · Duplicate pseudonyms: {format_int(sec.get('duplicate_pseudonyms_found'))}",
                f"Checks — ref:{sec.get('referential_integrity_passed', '—')} · schema:{sec.get('schema_leakage_passed', '—')} · value:{sec.get('value_leakage_passed', '—')} · secret:{sec.get('secret_leakage_passed', '—')} · repro:{sec.get('reproducibility_check_passed', '—')}",
            ]
        else:
            details = [
                f"SQL validation: {sec.get('sql_validation_status', '—')} · Python verification: {sec.get('independent_python_verification_status', '—')}",
                f"Methods agreed: {sec.get('methods_agreed', '—')} · Suppressed: {sec.get('suppressed', '—')}",
            ]
        detail_html = "<br>".join(esc(d) for d in details)
        border_hex = "#0D7C7B" if st_val == "SUCCESS" else ("#B91C1C" if st_val in {"FAILED", "MALFORMED"} else "#94A3B8")
        st.markdown(
            f'<div class="ct-card" style="margin-bottom:0.75rem;border-left:4px solid {border_hex};">'
            f'<div style="display:flex;justify-content:space-between;align-items:center;gap:0.8rem;flex-wrap:wrap;">'
            f'<div><span class="ct-mono" style="color:#64748B;font-size:0.74rem;">{esc(kicker)}</span> '
            f'<strong style="font-size:1.0rem;margin-left:0.4rem;">{esc(stage.title())}</strong></div>'
            f'{badge_html(st_val, status_tone(st_val))}'
            f"</div>"
            f'<div style="color:#475569;font-size:0.86rem;margin:0.45rem 0;">{esc(desc)}</div>'
            f'<div class="ct-mono" style="font-size:0.78rem;color:#334155;line-height:1.55;">{detail_html}</div>'
            "</div>",
            unsafe_allow_html=True,
        )

    st.markdown(
        callout_html(
            "Pipeline execution scope",
            "Use the Overview page's Run Synthetic Pipeline Demo button to execute the fixed fictional cohort live. Arbitrary CSV uploads or direct modifications to the reference dataset are intentionally disabled.",
            tone="navy",
        ),
        unsafe_allow_html=True,
    )


def _render_data_quality(snapshot: DashboardSnapshot) -> None:
    st.markdown(
        page_header_html(
            "Audit & Normalization",
            "Data Quality",
            "Zero-silent-drop accounting, rejection reasons, unit-safety flags, and duplicate handling from GET /provenance.",
        ),
        unsafe_allow_html=True,
    )
    prov = snapshot.provenance
    if prov.status != "OK" or not isinstance(prov.data, dict):
        _render_api_banner(prov, "Provenance endpoint")
        return

    data = prov.data
    ing = safe_get(data, "ingestion_summary", default={})
    norm = safe_get(data, "normalization_summary", default={})
    files = ing.get("files") or []
    metrics = norm.get("metrics") or {}

    if not files:
        st.markdown(
            callout_html("No ingestion table data", "Ingestion stage evidence is unavailable or failed before table metrics were produced.", tone="amber"),
            unsafe_allow_html=True,
        )
        return

    sem = metrics.get("semantic_duplicate_variants_preserved") or {}
    sem_total = sum(v for v in sem.values() if isinstance(v, int) and not isinstance(v, bool)) if sem else None
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.markdown(kpi_card_html("Exact Duplicates Removed", format_int(metrics.get("exact_duplicates_removed")), "Deduplicated during ingestion", "amber"), unsafe_allow_html=True)
    with c2:
        st.markdown(kpi_card_html("Semantic Variants Preserved", format_int(sem_total), "Flagged, not silently dropped", "teal"), unsafe_allow_html=True)
    with c3:
        st.markdown(kpi_card_html("Globulin Ambiguous Flagged", format_int(metrics.get("globulin_ambiguous_unit_flagged_rows")), "No blind 10× conversion", "amber"), unsafe_allow_html=True)
    with c4:
        st.markdown(kpi_card_html("eGFR Distinct Defs Flagged", format_int(metrics.get("egfr_distinct_definition_flagged_rows")), "Never pooled across definitions", "teal"), unsafe_allow_html=True)

    st.markdown('<div class="ct-section-label">Visual Breakdown</div>', unsafe_allow_html=True)
    col_l, col_r = st.columns([1.0, 1.15])
    with col_l:
        vol_fig = build_ingestion_volume_chart(files)
        if vol_fig:
            st.plotly_chart(vol_fig, width="stretch", config=PLOTLY_CHART_CONFIG)
        else:
            st.markdown(callout_html("Empty dataset", "All tables contain zero ingested records.", tone="navy"), unsafe_allow_html=True)
    with col_r:
        act_fig = build_quality_actions_chart(metrics)
        if act_fig:
            st.plotly_chart(act_fig, width="stretch", config=PLOTLY_CHART_CONFIG)
        else:
            st.markdown(callout_html("No flagged quality actions", "No non-zero normalization transformations or anomalies recorded.", tone="navy"), unsafe_allow_html=True)

    st.markdown('<div class="ct-section-label">Rejection Reasons &amp; Source Anomalies</div>', unsafe_allow_html=True)
    reason_rows = []
    for f in files:
        tname = str(f.get("table_name", "—"))
        for r_code, r_cnt in (f.get("rejection_counts_by_reason") or {}).items():
            reason_rows.append([
                (tname, "ct-mono", False),
                (badge_html("REJECTED", "red"), "", True),
                (str(r_code), "ct-mono", False),
                (format_int(r_cnt), "ct-num", False),
            ])
        for a_code, a_cnt in (f.get("anomaly_counts_by_type") or {}).items():
            reason_rows.append([
                (tname, "ct-mono", False),
                (badge_html("ANOMALY (PRESERVED)", "amber"), "", True),
                (str(a_code), "ct-mono", False),
                (format_int(a_cnt), "ct-num", False),
            ])
    if reason_rows:
        st.markdown(
            render_table_html(
                [("Table", ""), ("Category", ""), ("Reason / Anomaly Code", ""), ("Rows", "ct-num")],
                reason_rows,
            ),
            unsafe_allow_html=True,
        )
    else:
        st.markdown(callout_html("Clean intake", "Zero rejections or ingestion anomalies recorded.", tone="teal"), unsafe_allow_html=True)

    st.markdown('<div class="ct-section-label">Normalization Reconciliation by Table</div>', unsafe_allow_html=True)
    norm_tables = norm.get("tables") or []
    if norm_tables:
        t_rows = []
        for t in norm_tables:
            ok = t.get("conservation_check_passed") is True
            tx_summary = ", ".join(f"{k}: {v:,}" for k, v in (t.get("transformation_counts") or {}).items()) or "None"
            t_rows.append([
                (str(t.get("table_name", "—")), "ct-mono", False),
                (format_int(t.get("rows_in")), "ct-num", False),
                (format_int(t.get("rows_out")), "ct-num", False),
                (format_int(t.get("rows_rejected")), "ct-num", False),
                (tx_summary, "ct-mono", False),
                (badge_html("CONSERVED" if ok else "MISMATCH", "teal" if ok else "red"), "", True),
            ])
        st.markdown(
            render_table_html(
                [("Table", ""), ("In", "ct-num"), ("Out", "ct-num"), ("Rejected", "ct-num"), ("Transformations", ""), ("Check", "")],
                t_rows,
            ),
            unsafe_allow_html=True,
        )

    st.markdown(
        callout_html(
            "Public projection scope",
            "Per-file raw filenames, per-file SHA-256 digests, and internal unavailable-metric notes are intentionally omitted from the public GET /provenance response.",
            tone="navy",
        ),
        unsafe_allow_html=True,
    )


def _render_privacy_center(snapshot: DashboardSnapshot) -> None:
    st.markdown(
        page_header_html(
            "Governance & Safeguards",
            "Privacy Center",
            "Honest separation of pseudonymization vs anonymization, exclusion policy, and disclosure limits.",
        ),
        unsafe_allow_html=True,
    )
    priv = safe_get(snapshot.provenance.data, "privacy_summary", default={}) if snapshot.provenance.status == "OK" else {}
    policy = snapshot.privacy_policy.data if snapshot.privacy_policy.status == "OK" else {}

    st.markdown(
        callout_html(
            "Pseudonymization is NOT anonymization",
            "Stable HMAC-SHA256 tokens remain linkable across tables and reruns with the same secret key. "
            "Aggregate-only serving and strict small-cohort suppression remain mandatory.",
            tone="amber",
        ),
        unsafe_allow_html=True,
    )

    c1, c2, c3, c4 = st.columns(4)
    min_cs = policy.get("min_cohort_size") or priv.get("min_cohort_size_policy")
    with c1:
        st.markdown(kpi_card_html("Algorithm", str(priv.get("pseudonym_algorithm") or "—"), "Key never stored in DB or Git", "navy"), unsafe_allow_html=True)
    with c2:
        st.markdown(kpi_card_html("Cohort Threshold", f"≥ {format_int(min_cs)}" if min_cs is not None else "—", "Immutable lower bound in API", "teal"), unsafe_allow_html=True)
    with c3:
        st.markdown(kpi_card_html("Direct ID Cols Dropped", format_int(priv.get("direct_identifier_columns_excluded_count")), f"{format_int(priv.get('total_columns_excluded_across_tables_count'))} total cols excluded", "teal"), unsafe_allow_html=True)
    with c4:
        st.markdown(kpi_card_html("Duplicate Pseudonyms", format_int(priv.get("duplicate_pseudonyms_found")), "Derived from patients.Id (never SSN)", "teal" if priv.get("duplicate_pseudonyms_found") == 0 else "red"), unsafe_allow_html=True)

    col_l, col_r = st.columns(2)
    with col_l:
        st.markdown('<div class="ct-section-label">Validation Checks (GET /provenance)</div>', unsafe_allow_html=True)
        if priv:
            checks = [
                ("Referential integrity", priv.get("referential_integrity_passed")),
                ("Schema leakage scan", priv.get("schema_leakage_passed")),
                ("Value leakage scan", priv.get("value_leakage_passed")),
                ("Secret leakage scan", priv.get("secret_leakage_passed")),
                ("Reproducibility check", priv.get("reproducibility_check_passed")),
                ("Marked as anonymized (must be False)", priv.get("is_anonymized") is False),
            ]
            rows = [
                [(lbl, "", False), (badge_html("PASSED" if ok is True else ("FAILED" if ok is False else "—"), "teal" if ok is True else ("red" if ok is False else "slate")), "", True)]
                for lbl, ok in checks
            ]
            st.markdown(render_table_html([("Control", ""), ("Status", "")], rows), unsafe_allow_html=True)
        else:
            _render_api_banner(snapshot.provenance, "Provenance endpoint")

    with col_r:
        st.markdown('<div class="ct-section-label">Excluded Identifier Categories (GET /privacy/policy)</div>', unsafe_allow_html=True)
        omitted = policy.get("omitted_sensitive_fields") or []
        if omitted:
            items = [(str(x), "", False) for x in omitted]
            st.markdown(render_table_html([("Excluded Scope", "")], [[it] for it in items]), unsafe_allow_html=True)
        else:
            _render_api_banner(snapshot.privacy_policy, "Privacy policy endpoint")

    st.markdown('<div class="ct-section-label">Cumulative-Query Risks &amp; Known Limitations</div>', unsafe_allow_html=True)
    risk_text = policy.get("cumulative_query_risk_summary") or (
        "Single-query minimum cohort suppression reduces direct small-cell disclosure but does not prevent "
        "all overlapping-query differencing attacks or numeric threshold sweeps. Production deployments require "
        "complementary suppression, query auditing/budgeting, coarse binning, or calibrated differential privacy."
    )
    st.markdown(callout_html("Differencing &amp; reconstruction risk", str(risk_text), tone="navy"), unsafe_allow_html=True)


def _render_research_explorer(snapshot: DashboardSnapshot, cache_nonce: int) -> None:
    st.markdown(
        page_header_html(
            "Aggregate-Only Queries",
            "Research Explorer",
            "Live queries to the FastAPI backend enforcing strict cohort suppression, rate limiting, and unit separation.",
        ),
        unsafe_allow_html=True,
    )
    if snapshot.health.status != "OK":
        _render_api_banner(snapshot.health, "Query API")
        return

    api_url = snapshot.api_base_url

    st.markdown('<div class="ct-section-label">Official Research Question</div>', unsafe_allow_html=True)
    res = snapshot.research
    if res.status == "OK" and res.data:
        codes = res.data.get("clinical_codes") or {}
        codes_html = " ".join(badge_html(f"{k}: {v}", "slate") for k, v in codes.items())
        agreed = res.data.get("verification_agreed") is True
        st.markdown(
            '<div class="ct-research-box">'
            f'<div style="display:flex;gap:0.45rem;flex-wrap:wrap;align-items:center;">'
            f'{badge_html("SQL + PYTHON AGREED" if agreed else "DISAGREEMENT", "teal" if agreed else "red")}'
            f'{badge_html(f"THRESHOLD ≥ {res.data.get("min_cohort_size")}", "slate")}'
            f'{badge_html("OBSERVATIONAL ONLY", "slate")}'
            "</div>"
            f'<div class="ct-research-q">{esc(res.data.get("research_question", ""))}</div>'
            f'<div style="display:flex;align-items:baseline;gap:1rem;flex-wrap:wrap;margin-bottom:0.85rem;">'
            f'<span class="ct-research-num">{esc(format_int(res.data.get("qualifying_patient_count")))}</span>'
            '<span style="color:#334155;font-size:0.94rem;">distinct qualifying patients</span>'
            "</div>"
            f'<div style="display:flex;gap:0.4rem;flex-wrap:wrap;margin-bottom:0.75rem;">{codes_html}</div>'
            f'<div style="font-size:0.80rem;color:#64748B;">'
            "Criteria note: HbA1c strictly above 5.7% measured strictly after the patient's first metformin start date. "
            f'{esc(res.data.get("observational_disclaimer", ""))}'
            "</div>"
            "</div>",
            unsafe_allow_html=True,
        )
    else:
        _render_api_banner(res, "Research endpoint")

    st.markdown('<div class="ct-section-label">Aggregate Cohort Explorer</div>', unsafe_allow_html=True)
    tab_diag, tab_med, tab_lab = st.tabs(["Diagnoses", "Medications", "Laboratory Summaries"])

    with tab_diag:
        c1, c2, c3 = st.columns([1.0, 1.4, 0.7])
        with c1:
            d_code = st.text_input("SNOMED Code (exact)", placeholder="e.g. 44054006", key="diag_code")
        with c2:
            d_search = st.text_input("Description Contains", placeholder="e.g. diabetes", key="diag_search")
        with c3:
            d_limit = st.number_input("Max Groups", min_value=1, max_value=100, value=15, key="diag_limit")
        d_res = _cached_aggregate_diagnoses(api_url, d_code, d_search, int(d_limit), cache_nonce)
        if d_res.status == "OK" and d_res.data:
            rows = d_res.data.get("results") or []
            if not rows:
                st.markdown(callout_html("No disclosed groups", "No diagnosis groups met the filter and minimum cohort threshold.", tone="navy"), unsafe_allow_html=True)
            else:
                fig = build_aggregate_bar_chart(rows, label_key="diagnosis_description", secondary_key="diagnosis_code", title="Disclosed Diagnoses (Distinct Patients)")
                if fig:
                    st.plotly_chart(fig, width="stretch", config=PLOTLY_CHART_CONFIG)
                t_rows = [
                    [
                        (str(r.get("diagnosis_code", "—")), "ct-mono", False),
                        (str(r.get("diagnosis_description", "—")), "", False),
                        (format_int(r.get("distinct_patient_count")), "ct-num", False),
                        (format_int(r.get("record_count")), "ct-num", False),
                    ]
                    for r in rows
                ]
                st.markdown(render_table_html([("SNOMED", ""), ("Description", ""), ("Patients", "ct-num"), ("Records", "ct-num")], t_rows), unsafe_allow_html=True)
        else:
            _render_api_banner(d_res, "Diagnosis query")

    with tab_med:
        c1, c2, c3 = st.columns([1.0, 1.4, 0.7])
        with c1:
            m_code = st.text_input("RxNorm Code (exact)", placeholder="e.g. 860975 or 1373463", key="med_code")
        with c2:
            m_search = st.text_input("Generic Name Contains", placeholder="e.g. metformin", key="med_search")
        with c3:
            m_limit = st.number_input("Max Groups", min_value=1, max_value=100, value=15, key="med_limit")
        m_res = _cached_aggregate_medications(api_url, m_code, m_search, int(m_limit), cache_nonce)
        if m_res.status == "OK" and m_res.data:
            rows = m_res.data.get("results") or []
            if not rows:
                st.markdown(callout_html("No disclosed groups", "No medication groups met the filter and minimum cohort threshold.", tone="navy"), unsafe_allow_html=True)
            else:
                fig = build_aggregate_bar_chart(rows, label_key="generic_name", secondary_key="medication_code", title="Disclosed Medications (Distinct Patients)")
                if fig:
                    st.plotly_chart(fig, width="stretch", config=PLOTLY_CHART_CONFIG)
                t_rows = [
                    [
                        (str(r.get("medication_code", "—")), "ct-mono", False),
                        (str(r.get("generic_name") or "Unmapped (brand-only)"), "", False),
                        (badge_html(str(r.get("mapping_method", "—")), "teal" if r.get("mapping_method") == "EXACT_CODE_MAP" else "slate"), "", True),
                        (format_int(r.get("distinct_patient_count")), "ct-num", False),
                        (format_int(r.get("record_count")), "ct-num", False),
                    ]
                    for r in rows
                ]
                st.markdown(render_table_html([("RxNorm", ""), ("Generic Name", ""), ("Mapping", ""), ("Patients", "ct-num"), ("Records", "ct-num")], t_rows), unsafe_allow_html=True)
        else:
            _render_api_banner(m_res, "Medication query")

    with tab_lab:
        c1, c2, c3, c4 = st.columns([1.0, 0.9, 0.8, 0.7])
        with c1:
            l_code = st.text_input("LOINC Code (exact)", placeholder="e.g. 4548-4, 10834-0, 33914-3", key="lab_code")
        with c2:
            l_unit = st.text_input("Normalized Unit", placeholder="e.g. %", key="lab_unit")
        with c3:
            l_gt_txt = st.text_input("Value >", placeholder="e.g. 5.7", key="lab_gt")
        with c4:
            l_limit = st.number_input("Max Groups", min_value=1, max_value=100, value=15, key="lab_limit")

        l_gt, parse_err = _parse_optional_finite_float(l_gt_txt)

        if parse_err:
            st.markdown(callout_html("Invalid filter", parse_err, tone="amber"), unsafe_allow_html=True)
        else:
            l_res = _cached_aggregate_labs(api_url, l_code, l_unit, l_gt, int(l_limit), cache_nonce)
            if l_res.status == "OK" and l_res.data:
                rows = l_res.data.get("results") or []
                if not rows:
                    st.markdown(callout_html("No disclosed groups", "No laboratory groups met the filter and minimum cohort threshold.", tone="navy"), unsafe_allow_html=True)
                else:
                    for r in rows:
                        if r.get("unit_safety_warning"):
                            st.markdown(callout_html(f"Unit safety — {r.get('observation_code')}", str(r["unit_safety_warning"]), tone="amber"), unsafe_allow_html=True)
                            break
                    iqr_fig = build_lab_iqr_chart(rows)
                    if iqr_fig:
                        st.plotly_chart(iqr_fig, width="stretch", config=PLOTLY_CHART_CONFIG)
                    t_rows = [
                        [
                            (str(r.get("observation_code", "—")), "ct-mono", False),
                            (str(r.get("description", "—")), "", False),
                            (str(r.get("normalized_unit") or "—"), "ct-mono", False),
                            (format_int(r.get("distinct_patient_count")), "ct-num", False),
                            (str(r.get("p25_value", "—")), "ct-num", False),
                            (str(r.get("median_value", "—")), "ct-num", False),
                            (str(r.get("p75_value", "—")), "ct-num", False),
                            (str(r.get("mean_value", "—")), "ct-num", False),
                        ]
                        for r in rows
                    ]
                    st.markdown(
                        render_table_html(
                            [("LOINC", ""), ("Test", ""), ("Unit", ""), ("Patients", "ct-num"), ("P25", "ct-num"), ("Median", "ct-num"), ("P75", "ct-num"), ("Mean", "ct-num")],
                            t_rows,
                        ),
                        unsafe_allow_html=True,
                    )
                    st.markdown(
                        callout_html("Privacy protection", "Raw min/max values are intentionally suppressed; only robust quantiles (P25, Median, P75) and mean are exposed.", tone="navy"),
                        unsafe_allow_html=True,
                    )
            else:
                _render_api_banner(l_res, "Laboratory query")


def _render_provenance_ledger(snapshot: DashboardSnapshot) -> None:
    st.markdown(
        page_header_html(
            "Cryptographic Audit Trail",
            "Provenance Ledger",
            "Allowlisted SHA-256 fingerprints and end-to-end table reconciliation served exclusively from GET /provenance.",
        ),
        unsafe_allow_html=True,
    )
    prov = snapshot.provenance
    if prov.status != "OK" or not isinstance(prov.data, dict):
        _render_api_banner(prov, "Provenance endpoint")
        return

    data = prov.data
    overall = str(data.get("overall_status", "UNKNOWN"))
    completed = data.get("completed_stages") or []

    c1, c2, c3 = st.columns(3)
    with c1:
        st.markdown(kpi_card_html("Overall Status", overall, f"Schema v{data.get('schema_version', '—')}", "teal" if overall == "SUCCESS" else ("amber" if overall == "PARTIAL" else "red")), unsafe_allow_html=True)
    with c2:
        st.markdown(kpi_card_html("Completed Stages", f"{len(completed)} / 4", ", ".join(completed) or "none", "navy"), unsafe_allow_html=True)
    with c3:
        st.markdown(kpi_card_html("Timestamp (UTC)", str(data.get("generated_at_utc", "—"))[:19].replace("T", " "), "Strict UTC offset (+00:00)", "teal"), unsafe_allow_html=True)

    st.markdown('<div class="ct-section-label">Public Run Metadata &amp; SHA-256 Fingerprints</div>', unsafe_allow_html=True)
    fps = data.get("fingerprints") or {}
    out_fps = fps.get("output_artifacts_sha256") or {}
    meta_rows = [
        ("Pipeline Version", data.get("pipeline_version", "—")),
        ("Schema Version", data.get("schema_version", "—")),
        ("Pseudonym Algorithm", safe_get(data, "non_secret_config", "pseudonym_algorithm", default="—")),
    ]
    meta_html = "".join(
        f'<div class="ct-hash-row"><span class="ct-hash-key">{esc(k)}</span><span class="ct-hash-val">{esc(v)}</span></div>'
        for k, v in meta_rows
    )
    st.markdown(f'<div class="ct-card" style="margin-bottom:0.65rem;">{meta_html}</div>', unsafe_allow_html=True)

    fp_copy_rows: list[tuple[str, str | None]] = [
        ("Configuration SHA-256", fps.get("config_sha256")),
        ("Source Dataset SHA-256", fps.get("source_dataset_sha256")),
    ]
    for logical_label, digest in out_fps.items():
        fp_copy_rows.append((f"Output Artifact ({logical_label})", digest))
    st.iframe(
        fingerprint_copy_component_html(fp_copy_rows),
        height=max(145, 58 * len(fp_copy_rows) + 28),
    )
    st.markdown(callout_html("Fingerprint scope", str(data.get("integrity_note", "")), tone="navy"), unsafe_allow_html=True)

    ing_files = safe_get(data, "ingestion_summary", "files", default=[])
    if ing_files:
        st.markdown('<div class="ct-section-label">1. Source Ingestion Reconciliation</div>', unsafe_allow_html=True)
        i_rows = [
            [
                (str(f.get("table_name", "—")), "ct-mono", False),
                (format_int(f.get("rows_read")), "ct-num", False),
                (format_int(f.get("rows_accepted")), "ct-num", False),
                (format_int(f.get("rows_rejected")), "ct-num", False),
                (badge_html("VALID" if f.get("schema_valid") else "INVALID", "teal" if f.get("schema_valid") else "red"), "", True),
                (badge_html("OK" if f.get("conservation_check_passed") else "FAIL", "teal" if f.get("conservation_check_passed") else "red"), "", True),
            ]
            for f in ing_files
        ]
        st.markdown(render_table_html([("Table", ""), ("Read", "ct-num"), ("Accepted", "ct-num"), ("Rejected", "ct-num"), ("Schema", ""), ("Check", "")], i_rows), unsafe_allow_html=True)

    norm_tables = safe_get(data, "normalization_summary", "tables", default=[])
    if norm_tables:
        st.markdown('<div class="ct-section-label">2. Normalization Reconciliation</div>', unsafe_allow_html=True)
        n_rows = [
            [
                (str(t.get("table_name", "—")), "ct-mono", False),
                (format_int(t.get("rows_in")), "ct-num", False),
                (format_int(t.get("rows_out")), "ct-num", False),
                (format_int(t.get("rows_rejected")), "ct-num", False),
                (badge_html("OK" if t.get("conservation_check_passed") else "FAIL", "teal" if t.get("conservation_check_passed") else "red"), "", True),
            ]
            for t in norm_tables
        ]
        st.markdown(render_table_html([("Table", ""), ("In", "ct-num"), ("Out", "ct-num"), ("Rejected", "ct-num"), ("Check", "")], n_rows), unsafe_allow_html=True)

    priv_rec = safe_get(data, "privacy_summary", "table_reconciliation", default=[])
    if priv_rec:
        st.markdown('<div class="ct-section-label">3. Privacy Table Reconciliation (4 Minimal Records)</div>', unsafe_allow_html=True)
        p_rows = [
            [
                (str(r.get("norm_table", "—")), "ct-mono", False),
                (format_int(r.get("norm_rows")), "ct-num", False),
                (format_int(r.get("clean_rows")), "ct-num", False),
                (badge_html("MATCHED" if r.get("matched") else "MISMATCH", "teal" if r.get("matched") else "red"), "", True),
            ]
            for r in priv_rec
        ]
        st.markdown(render_table_html([("Normalized Table", ""), ("Norm Rows", "ct-num"), ("Clean Rows", "ct-num"), ("Status", "")], p_rows), unsafe_allow_html=True)

    rv = safe_get(data, "research_verification", default={})
    if rv:
        st.markdown('<div class="ct-section-label">4. Research Verification Status</div>', unsafe_allow_html=True)
        st.markdown(
            render_table_html(
                [("Query ID", ""), ("SQL Validation", ""), ("Python Verification", ""), ("Agreed", ""), ("Suppressed", ""), ("Disclosed Count", "ct-num")],
                [[
                    (str(rv.get("query_id", "—")), "ct-mono", False),
                    (badge_html(str(rv.get("sql_validation_status", "—")), status_tone(rv.get("sql_validation_status"))), "", True),
                    (badge_html(str(rv.get("independent_python_verification_status", "—")), status_tone(rv.get("independent_python_verification_status"))), "", True),
                    (str(rv.get("methods_agreed", "—")), "ct-mono", False),
                    (str(rv.get("suppressed", "—")), "ct-mono", False),
                    ("SUPPRESSED" if rv.get("suppressed") else format_int(rv.get("qualifying_patient_count")), "ct-num", False),
                ]],
            ),
            unsafe_allow_html=True,
        )

    st.markdown('<div class="ct-section-label">Validated Public Provenance JSON</div>', unsafe_allow_html=True)
    raw_json = json.dumps(data, indent=2)
    st.download_button(
        label="Download Public Provenance JSON",
        data=raw_json,
        file_name="public_provenance.json",
        mime="application/json",
    )
    with st.expander("Inspect Public JSON Payload", expanded=False):
        st.code(raw_json, language="json")


def main() -> None:
    st.set_page_config(
        page_title="CohortProof — Clinical Provenance & Research Platform",
        page_icon=str(LOGO_MARK_PATH),
        layout="wide",
        initial_sidebar_state="expanded",
    )
    st.markdown(CLINTRACE_CSS, unsafe_allow_html=True)

    resolved = resolve_api_base_url()
    configured_url = resolved.url or ""

    # Honour optional explicit session override (used by AppTest & Connection Settings).
    custom_url = str(st.session_state.get("ct_custom_api_url", "")).strip()
    if not custom_url and "ct_api_url" in st.session_state:
        legacy_override = str(st.session_state.get("ct_api_url", "")).strip()
        if legacy_override and legacy_override != configured_url:
            custom_url = legacy_override
            st.session_state["ct_custom_api_url"] = legacy_override

    if custom_url:
        norm_custom, err_custom = normalize_api_base_url(custom_url)
        active_url = norm_custom if err_custom is None and norm_custom is not None else custom_url
        active_source = "custom"
        active_config_error = err_custom
    else:
        active_url = configured_url
        active_source = resolved.source
        active_config_error = None if resolved.is_valid else (resolved.error_message or "Invalid backend API URL.")

    cache_nonce = int(st.session_state.get("ct_cache_nonce", 0))

    if active_config_error is not None:
        cfg_err = ApiResult(
            status="INVALID_CONFIG",
            error_code="INVALID_API_URL",
            error_message=active_config_error,
        )
        snapshot = DashboardSnapshot(
            health=cfg_err,
            privacy_policy=cfg_err,
            research=cfg_err,
            provenance=cfg_err,
            api_base_url="",
            api_source=active_source,
            backend_mode="Invalid configuration",
            fetched_at_utc="—",
            warnings=[active_config_error],
        )
    else:
        snapshot = _cached_snapshot(active_url, active_source, cache_nonce)

    page, refresh_clicked, input_custom_url, reset_clicked = _render_sidebar(
        snapshot,
        active_url,
        active_source,
        configured_url,
    )

    if reset_clicked:
        st.session_state["ct_custom_api_url"] = ""
        st.session_state.pop("ct_api_url", None)
        _invalidate_api_cache()
        st.rerun()
    elif input_custom_url != custom_url:
        st.session_state["ct_custom_api_url"] = input_custom_url
        _invalidate_api_cache()
        st.rerun()
    elif refresh_clicked:
        _invalidate_api_cache()
        st.rerun()

    if page == "Overview":
        _render_overview(snapshot)
    elif page == "Data Pipeline":
        _render_pipeline(snapshot)
    elif page == "Data Quality":
        _render_data_quality(snapshot)
    elif page == "Privacy Center":
        _render_privacy_center(snapshot)
    elif page == "Research Explorer":
        _render_research_explorer(snapshot, cache_nonce)
    elif page == "Provenance Ledger":
        _render_provenance_ledger(snapshot)


if __name__ == "__main__":
    main()
