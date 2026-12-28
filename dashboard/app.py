"""CohortProof — Clinical Research Intelligence Dashboard (Streamlit).

Connects exclusively to:
- Validated provenance ledger JSON (`outputs/provenance_ledger.json`, schema v1.3.0)
- Live aggregate-only FastAPI backend (`CLINTRACE_API_URL`, default http://127.0.0.1:8000)

Never hardcodes real-data metrics, never reads restricted CSVs/staging DBs/keys,
never silently substitutes fake fallback data, and never exposes patient-level rows.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# Ensure project root is importable when launched via `streamlit run dashboard/app.py`.
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import streamlit as st

from clintrace.provenance import DEFAULT_PROVENANCE_LEDGER_PATH
from dashboard.charts import (
    PLOTLY_CHART_CONFIG,
    build_aggregate_bar_chart,
    build_ingestion_volume_chart,
    build_lab_iqr_chart,
    build_quality_actions_chart,
)
from dashboard.data_loader import (
    DEFAULT_API_BASE_URL,
    ApiResult,
    ClinTraceApiClient,
    DashboardSnapshot,
    LedgerLoadResult,
    format_int,
    friendly_ledger_label,
    load_dashboard_snapshot,
    safe_get,
)
from dashboard.theme import (
    CLINTRACE_CSS,
    badge_html,
    callout_html,
    esc,
    fingerprint_copy_component_html,
    kpi_card_html,
    page_header_html,
    render_table_html,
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

LEDGER_SECTION_BY_STAGE = {
    "ingestion": "source_ingestion",
    "normalization": "normalization",
    "privacy": "privacy",
    "research": "research_verification",
}


def _stage_css_class(status: str) -> str:
    val = status.upper()
    if val == "SUCCESS":
        return "ct-stage-ok"
    if val in {"PARTIAL", "WARNING"}:
        return "ct-stage-warn"
    if val in {"FAILED", "MALFORMED"}:
        return "ct-stage-fail"
    return "ct-stage-na"


def _stage_summary_lines(stage: str, ledger_data: dict[str, Any]) -> str:
    sec = safe_get(ledger_data, LEDGER_SECTION_BY_STAGE[stage], default={})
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


def _render_pipeline_strip(ledger: LedgerLoadResult) -> None:
    cards = []
    for stage in ("ingestion", "normalization", "privacy", "research"):
        kicker, _ = STAGE_DESCRIPTIONS[stage]
        if not ledger.is_available or ledger.data is None:
            st_val = "UNAVAILABLE"
            metric_html = "No validated ledger evidence"
        else:
            st_val = str(safe_get(ledger.data, LEDGER_SECTION_BY_STAGE[stage], "stage_status", default="UNAVAILABLE"))
            metric_html = _stage_summary_lines(stage, ledger.data)
        cards.append(
            f'<div class="ct-stage {_stage_css_class(st_val)}">'
            f'<div class="ct-stage-num">{esc(kicker)}</div>'
            f'<div class="ct-stage-title">{esc(stage.title())}</div>'
            f'{badge_html(st_val, status_tone(st_val))}'
            f'<div class="ct-stage-metric">{metric_html}</div>'
            "</div>"
        )
    st.markdown(f'<div class="ct-pipeline-grid">{"".join(cards)}</div>', unsafe_allow_html=True)


def _render_unavailable_ledger_banner(ledger: LedgerLoadResult) -> None:
    tone = "red" if ledger.status == "INVALID" else "amber"
    title = "Provenance ledger invalid" if ledger.status == "INVALID" else "Provenance ledger unavailable"
    st.markdown(
        callout_html(title, ledger.error_message or "No ledger file loaded.", tone=tone),
        unsafe_allow_html=True,
    )


def _render_unavailable_api_banner(api_result: ApiResult, context: str) -> None:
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
    else:
        st.markdown(
            callout_html(
                f"{context} unavailable",
                api_result.error_message or "Start the FastAPI server and click Refresh Live Data.",
                tone="red" if api_result.status == "ERROR" else "amber",
            ),
            unsafe_allow_html=True,
        )


def _render_sidebar(
    snapshot: DashboardSnapshot,
    ledger_path: str,
    api_url: str,
) -> tuple[str, bool, str, str]:
    with st.sidebar:
        st.markdown(
            '<div class="ct-brand">'
            '<div class="ct-brand-mark">'
            '<span class="ct-brand-glyph">CP</span>'
            '<span class="ct-brand-name">CohortProof</span>'
            "</div>"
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

        st.markdown('<div class="ct-nav-label">Live Sources</div>', unsafe_allow_html=True)
        ledger_color = "#2DD4BF" if snapshot.ledger.overall_status == "SUCCESS" else (
            "#F59E0B" if snapshot.ledger.overall_status == "PARTIAL" else "#EF4444"
        )
        api_color = "#2DD4BF" if snapshot.health.status == "OK" else "#F59E0B"
        st.markdown(
            '<div style="padding:0.25rem 0.25rem 0.65rem 0.25rem;">'
            f'<div class="ct-side-row"><span><span class="ct-side-dot" style="background:{ledger_color}"></span>Ledger</span>'
            f'<span class="ct-mono">{esc(snapshot.ledger.overall_status)}</span></div>'
            f'<div class="ct-side-row"><span><span class="ct-side-dot" style="background:{api_color}"></span>Query API</span>'
            f'<span class="ct-mono">{esc("ONLINE" if snapshot.health.status == "OK" else "OFFLINE")}</span></div>'
            "</div>",
            unsafe_allow_html=True,
        )

        refresh_clicked = st.button("Refresh Live Data", key="ct_refresh_btn")

        with st.expander("Connection Settings", expanded=False):
            new_api_url = st.text_input("FastAPI Base URL", value=api_url, key="ct_api_url")
            ledger_label = friendly_ledger_label(ledger_path)
            st.markdown(
                f'<div style="font-size:0.76rem;color:#CBD5E1;margin:0.35rem 0 0.2rem 0;">'
                f'<strong>Ledger source:</strong> {esc(ledger_label)}'
                "</div>",
                unsafe_allow_html=True,
            )
            override_input = st.text_input(
                "Custom ledger path (optional)",
                value="",
                placeholder="Leave blank for project ledger",
                key="ct_ledger_override",
            )
            new_ledger_path = override_input.strip() if override_input.strip() else ledger_path

        version = safe_get(snapshot.ledger.data, "run_metadata", "pipeline_version") or safe_get(
            snapshot.health.data, "pipeline_version", default="—"
        )
        schema_ver = safe_get(snapshot.ledger.data, "pipeline_integrity", "ledger_schema_version", default="—")
        st.markdown(
            '<div class="ct-side-footer">'
            f'Pipeline <span class="ct-mono">v{esc(version)}</span> · '
            f'Ledger <span class="ct-mono">v{esc(schema_ver)}</span><br>'
            "Aggregate-only · Pseudonymized<br>"
            "No patient-level records exposed."
            "</div>",
            unsafe_allow_html=True,
        )
    return page, refresh_clicked, new_ledger_path, new_api_url


def _render_overview(snapshot: DashboardSnapshot) -> None:
    ledger = snapshot.ledger
    data = ledger.data

    overall = ledger.overall_status
    schema_ver = safe_get(data, "pipeline_integrity", "ledger_schema_version")
    min_cs = safe_get(snapshot.health.data, "min_cohort_size") or safe_get(
        data, "run_metadata", "non_secret_config", "min_cohort_size"
    )
    api_state = "API ONLINE" if snapshot.health.status == "OK" else "API OFFLINE"

    meta_badges = [
        badge_html(f"PROVENANCE: {overall}", "teal-dark" if overall == "SUCCESS" else ("amber" if overall == "PARTIAL" else "red")),
        badge_html(api_state, "teal-dark" if snapshot.health.status == "OK" else "amber"),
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
        if not ledger.is_available or not data:
            chain_nodes.append((label, "No ledger", "na"))
        else:
            st_raw = str(safe_get(data, LEDGER_SECTION_BY_STAGE[stage_key], "stage_status", default="UNAVAILABLE"))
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
        "Read-only research console backed by a SHA-256 verified provenance ledger "
        "and an aggregate-only FastAPI service enforcing strict small-cohort suppression."
        "</p>"
        f'<div class="ct-hero-meta">{"".join(meta_badges)}</div>'
        f"{verification_chain_html(chain_nodes)}"
        "</div>",
        unsafe_allow_html=True,
    )

    if not ledger.is_available:
        _render_unavailable_ledger_banner(ledger)
    elif overall == "FAILED":
        failed_stage = safe_get(data, "pipeline_integrity", "failed_stage", default="unknown")
        err_cat = safe_get(data, "pipeline_integrity", "safe_error_category", default="STAGE_FAILED")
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

    if snapshot.health.status != "OK":
        _render_unavailable_api_banner(snapshot.health, "Query API")

    # KPI Row — strictly derived from live validated artifacts, never hardcoded.
    rows_read = safe_get(data, "source_ingestion", "total_rows_read")
    rows_acc = safe_get(data, "source_ingestion", "total_rows_accepted")
    rows_rej = safe_get(data, "source_ingestion", "total_rows_rejected")
    patients = safe_get(data, "privacy", "patients_pseudonymized")
    completed = safe_get(data, "pipeline_integrity", "completed_stages", default=[])
    acc_pct = (
        f"{(rows_acc / rows_read) * 100:.2f}% acceptance rate"
        if isinstance(rows_read, int) and isinstance(rows_acc, int) and rows_read > 0
        else "No ingested rows"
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
                "Logged with reason codes; zero silent drops" if rows_rej is not None else "Ledger unavailable",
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
                "HMAC-SHA256 stable tokens (not anonymous)" if patients is not None else "Privacy report unavailable",
                "teal",
                index="03",
            ),
            unsafe_allow_html=True,
        )
    with c4:
        st.markdown(
            kpi_card_html(
                "Verified Stages",
                f"{len(completed)} / 4" if ledger.is_available else "—",
                f"Overall: {overall}",
                "teal" if overall == "SUCCESS" else ("amber" if overall == "PARTIAL" else "red"),
                index="04",
            ),
            unsafe_allow_html=True,
        )

    st.markdown('<div class="ct-section-label">Pipeline Lineage</div>', unsafe_allow_html=True)
    _render_pipeline_strip(ledger)

    # Bottom two-column spotlight: Research Result + Trust & Traceability
    left, right = st.columns([1.25, 1.0])
    with left:
        st.markdown('<div class="ct-section-label">Primary Research Query</div>', unsafe_allow_html=True)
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
        elif ledger.is_available and data:
            rv = safe_get(data, "research_verification", default={})
            if rv.get("suppressed") is True:
                st.markdown(
                    '<div class="ct-proof-card ct-proof-card-warn">'
                    '<div class="ct-proof-right">'
                    f'{badge_html("LEDGER · SUPPRESSED", "amber")}'
                    f'<div class="ct-research-q" style="font-size:0.95rem;">Research count below threshold (&lt; {esc(rv.get("min_cohort_size"))}). API offline.</div>'
                    "</div></div>",
                    unsafe_allow_html=True,
                )
            elif rv.get("final_result_available") is True:
                st.markdown(
                    '<div class="ct-proof-card ct-proof-card-slate">'
                    '<div class="ct-proof-grid">'
                    '<div class="ct-proof-left">'
                    '<div class="ct-proof-caption">Last Ledger Run</div>'
                    f'<div class="ct-research-num">{esc(format_int(rv.get("qualifying_patient_count")))}</div>'
                    f'{badge_html("API OFFLINE", "amber")}'
                    "</div>"
                    '<div class="ct-proof-right">'
                    f'{badge_html("FROM LEDGER · NOT LIVE", "slate")}'
                    '<div class="ct-research-q" style="font-size:0.95rem;margin-top:0.45rem;">Verified qualifying patients from the last validated provenance ledger. Start the FastAPI server for live queries.</div>'
                    f'<div style="font-size:0.79rem;color:#64748B;">{esc(rv.get("observational_disclaimer", ""))}</div>'
                    "</div></div></div>",
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    callout_html("Research result unavailable", "No verified research count is available.", tone="slate"),
                    unsafe_allow_html=True,
                )
        else:
            st.markdown(
                callout_html("Research result unavailable", "Start the Query API or generate a provenance ledger.", tone="slate"),
                unsafe_allow_html=True,
            )

    with right:
        st.markdown('<div class="ct-section-label">Trust &amp; Traceability</div>', unsafe_allow_html=True)
        priv = safe_get(data, "privacy", default={}) if data else {}
        src_fp = safe_get(data, "run_metadata", "source_dataset_fingerprint_sha256")
        out_fp = safe_get(data, "pipeline_integrity", "output_artifact_fingerprints_sha256", "clean_database")
        checks_rows = [
            ("Direct identifiers stripped", badge_html(f"{priv.get('direct_identifier_columns_excluded_count')} cols" if priv.get("direct_identifier_columns_excluded_count") is not None else "—", "teal" if priv.get("schema_leakage_passed") else "slate")),
            ("Value &amp; secret leak scan", badge_html("PASSED" if (priv.get("value_leakage_passed") and priv.get("secret_leakage_passed")) else "UNVERIFIED", "teal" if (priv.get("value_leakage_passed") and priv.get("secret_leakage_passed")) else "slate")),
            ("Source dataset SHA-256", badge_html(f"{src_fp[:12]}…" if isinstance(src_fp, str) else "MISSING", "teal" if src_fp else "amber")),
            ("Clean database SHA-256", badge_html(f"{out_fp[:12]}…" if isinstance(out_fp, str) else "MISSING", "teal" if out_fp else "amber")),
            ("Raw CSV upload / editing", badge_html("NOT SUPPORTED (CLI ONLY)", "slate")),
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
            "Verified stage-by-stage state derived strictly from the validated provenance ledger.",
        ),
        unsafe_allow_html=True,
    )
    ledger = snapshot.ledger
    if not ledger.is_available or ledger.data is None:
        _render_unavailable_ledger_banner(ledger)
        return

    data = ledger.data
    _render_pipeline_strip(ledger)

    failed_stage = safe_get(data, "pipeline_integrity", "failed_stage")
    err_cat = safe_get(data, "pipeline_integrity", "safe_error_category")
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
        sec = safe_get(data, LEDGER_SECTION_BY_STAGE[stage], default={})
        st_val = str(sec.get("stage_status", "UNAVAILABLE"))
        details: list[str] = []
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
        st.markdown(
            f'<div class="ct-card" style="margin-bottom:0.75rem;border-left:4px solid '
            f'{"#0D7C7B" if st_val == "SUCCESS" else ("#B91C1C" if st_val in {"FAILED","MALFORMED"} else "#94A3B8")};">'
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
            "Triggering raw CSV ingestion or pipeline reruns from the browser is intentionally out of scope. Execute runs via the local CLI: `python -m clintrace.cli <ingest|normalize|privatize|research|provenance>`.",
            tone="navy",
        ),
        unsafe_allow_html=True,
    )


def _render_data_quality(snapshot: DashboardSnapshot) -> None:
    st.markdown(
        page_header_html(
            "Audit & Normalization",
            "Data Quality",
            "Zero-silent-drop accounting, rejection reasons, unit-safety flags, and duplicate handling.",
        ),
        unsafe_allow_html=True,
    )
    ledger = snapshot.ledger
    if not ledger.is_available or ledger.data is None:
        _render_unavailable_ledger_banner(ledger)
        return

    data = ledger.data
    ing = safe_get(data, "source_ingestion", default={})
    norm = safe_get(data, "normalization", default={})
    files = ing.get("files") or []
    metrics = norm.get("metrics") or {}

    if not files:
        st.markdown(
            callout_html("No ingestion table data", "Ingestion stage evidence is unavailable or failed before table metrics were produced.", tone="amber"),
            unsafe_allow_html=True,
        )
        return

    # KPI row
    sem = metrics.get("semantic_duplicate_variants_preserved") or {}
    sem_total = sum(v for v in sem.values() if isinstance(v, int)) if sem else None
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
        tname = f.get("table_name", "—")
        for r_code, r_cnt in (f.get("rejection_counts_by_reason") or {}).items():
            reason_rows.append([
                (tname, "ct-mono", False),
                (badge_html("REJECTED", "red"), "", True),
                (r_code, "ct-mono", False),
                (format_int(r_cnt), "ct-num", False),
            ])
        for a_code, a_cnt in (f.get("anomaly_counts_by_type") or {}).items():
            reason_rows.append([
                (tname, "ct-mono", False),
                (badge_html("ANOMALY (PRESERVED)", "amber"), "", True),
                (a_code, "ct-mono", False),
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
                (t.get("table_name", "—"), "ct-mono", False),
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

    unavailable = metrics.get("unavailable_metrics") or []
    if unavailable:
        st.markdown(
            callout_html(
                "Transparency — unavailable metrics",
                "Not computed by the current pipeline (never fabricated): " + ", ".join(str(x) for x in unavailable) + ".",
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
    ledger = snapshot.ledger
    priv = safe_get(ledger.data, "privacy", default={}) if ledger.is_available else {}
    policy = snapshot.privacy_policy.data if snapshot.privacy_policy.status == "OK" else {}

    st.markdown(
        callout_html(
            "Pseudonymization is NOT anonymization",
            "Stable HMAC-SHA256 tokens remain linkable across tables and reruns with the same local secret key. "
            "Aggregate-only serving and strict small-cohort suppression remain mandatory.",
            tone="amber",
        ),
        unsafe_allow_html=True,
    )

    c1, c2, c3, c4 = st.columns(4)
    min_cs = policy.get("min_cohort_size") or priv.get("min_cohort_size_policy")
    with c1:
        st.markdown(kpi_card_html("Algorithm", str(priv.get("pseudonym_algorithm") or "—"), "Key stored locally outside Git", "navy"), unsafe_allow_html=True)
    with c2:
        st.markdown(kpi_card_html("Cohort Threshold", f"≥ {format_int(min_cs)}" if min_cs is not None else "—", "Immutable lower bound in API", "teal"), unsafe_allow_html=True)
    with c3:
        st.markdown(kpi_card_html("Direct ID Cols Dropped", format_int(priv.get("direct_identifier_columns_excluded_count")), f"{format_int(priv.get('total_columns_excluded_across_tables_count'))} total cols excluded", "teal"), unsafe_allow_html=True)
    with c4:
        st.markdown(kpi_card_html("Duplicate Pseudonyms", format_int(priv.get("duplicate_pseudonyms_found")), "Derived from patients.Id (never SSN)", "teal" if priv.get("duplicate_pseudonyms_found") == 0 else "red"), unsafe_allow_html=True)

    col_l, col_r = st.columns(2)
    with col_l:
        st.markdown('<div class="ct-section-label">Validation Checks (Ledger)</div>', unsafe_allow_html=True)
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
            _render_unavailable_ledger_banner(ledger)

    with col_r:
        st.markdown('<div class="ct-section-label">Excluded Identifier Categories</div>', unsafe_allow_html=True)
        omitted = policy.get("omitted_sensitive_fields") or []
        free_text = priv.get("free_text_fields_excluded") or []
        if omitted or free_text:
            items = [(f"API Policy: {x}", "ct-mono" if "." in str(x) else "", False) for x in omitted]
            items += [(f"Free-text dropped: {x}", "ct-mono", False) for x in free_text]
            st.markdown(render_table_html([("Excluded Scope", "")], [[it] for it in items]), unsafe_allow_html=True)
        else:
            st.markdown(callout_html("Policy details unavailable", "Start the Query API to load live `/privacy/policy` metadata.", tone="amber"), unsafe_allow_html=True)

    st.markdown('<div class="ct-section-label">Cumulative-Query Risks &amp; Known Limitations</div>', unsafe_allow_html=True)
    risk_text = policy.get("cumulative_query_risk_summary") or (
        "Single-query minimum cohort suppression reduces direct small-cell disclosure but does not prevent "
        "all overlapping-query differencing attacks or numeric threshold sweeps. Production deployments require "
        "complementary suppression, query auditing/budgeting, coarse binning, or calibrated differential privacy."
    )
    st.markdown(callout_html("Differencing &amp; reconstruction risk", risk_text, tone="navy"), unsafe_allow_html=True)
    if priv.get("free_text_values_removed_note"):
        st.markdown(
            callout_html("Unavailable metric", f"Free-text dropped row count: {priv['free_text_values_removed_note']}.", tone="navy"),
            unsafe_allow_html=True,
        )


def _render_research_explorer(snapshot: DashboardSnapshot, api_url: str) -> None:
    st.markdown(
        page_header_html(
            "Aggregate-Only Queries",
            "Research Explorer",
            "Live queries to the FastAPI backend enforcing strict cohort suppression and unit separation.",
        ),
        unsafe_allow_html=True,
    )
    client = ClinTraceApiClient(api_url)

    if snapshot.health.status != "OK":
        _render_unavailable_api_banner(snapshot.health, "Query API")
        st.markdown(
            callout_html(
                "How to start the Query API",
                "Run `python -m clintrace.cli serve --db-path outputs/clintrace_clean.duckdb --host 127.0.0.1 --port 8000` in a separate terminal, then click Refresh Live Data.",
                tone="navy",
            ),
            unsafe_allow_html=True,
        )
        return

    # Official Research Question Spotlight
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
            f'<div style="font-size:0.80rem;color:#64748B;">{esc(res.data.get("observational_disclaimer", ""))}</div>'
            "</div>",
            unsafe_allow_html=True,
        )
    else:
        _render_unavailable_api_banner(res, "Research endpoint")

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
        d_res = client.get_diagnoses(code=d_code, search=d_search, limit=int(d_limit))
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
                        (r.get("diagnosis_code", "—"), "ct-mono", False),
                        (r.get("diagnosis_description", "—"), "", False),
                        (format_int(r.get("distinct_patient_count")), "ct-num", False),
                        (format_int(r.get("record_count")), "ct-num", False),
                    ]
                    for r in rows
                ]
                st.markdown(render_table_html([("SNOMED", ""), ("Description", ""), ("Patients", "ct-num"), ("Records", "ct-num")], t_rows), unsafe_allow_html=True)
        else:
            _render_unavailable_api_banner(d_res, "Diagnosis query")

    with tab_med:
        c1, c2, c3 = st.columns([1.0, 1.4, 0.7])
        with c1:
            m_code = st.text_input("RxNorm Code (exact)", placeholder="e.g. 860975 or 1373463", key="med_code")
        with c2:
            m_search = st.text_input("Generic Name Contains", placeholder="e.g. metformin", key="med_search")
        with c3:
            m_limit = st.number_input("Max Groups", min_value=1, max_value=100, value=15, key="med_limit")
        m_res = client.get_medications(code=m_code, search=m_search, limit=int(m_limit))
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
                        (r.get("medication_code", "—"), "ct-mono", False),
                        (r.get("generic_name") or "Unmapped (brand-only)", "", False),
                        (badge_html(str(r.get("mapping_method", "—")), "teal" if r.get("mapping_method") == "EXACT_CODE_MAP" else "slate"), "", True),
                        (format_int(r.get("distinct_patient_count")), "ct-num", False),
                        (format_int(r.get("record_count")), "ct-num", False),
                    ]
                    for r in rows
                ]
                st.markdown(render_table_html([("RxNorm", ""), ("Generic Name", ""), ("Mapping", ""), ("Patients", "ct-num"), ("Records", "ct-num")], t_rows), unsafe_allow_html=True)
        else:
            _render_unavailable_api_banner(m_res, "Medication query")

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

        l_gt: float | None = None
        parse_err: str | None = None
        if l_gt_txt.strip() != "":
            try:
                l_gt = float(l_gt_txt.strip())
            except ValueError:
                parse_err = "Value > must be a finite number."

        if parse_err:
            st.markdown(callout_html("Invalid filter", parse_err, tone="amber"), unsafe_allow_html=True)
        else:
            l_res = client.get_labs(code=l_code, unit=l_unit, gt=l_gt, limit=int(l_limit))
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
                            (r.get("observation_code", "—"), "ct-mono", False),
                            (r.get("description", "—"), "", False),
                            (r.get("normalized_unit") or "—", "ct-mono", False),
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
                _render_unavailable_api_banner(l_res, "Laboratory query")


def _render_provenance_ledger(snapshot: DashboardSnapshot) -> None:
    st.markdown(
        page_header_html(
            "Cryptographic Audit Trail",
            "Provenance Ledger",
            "Schema-validated SHA-256 fingerprints and end-to-end table reconciliation.",
        ),
        unsafe_allow_html=True,
    )
    ledger = snapshot.ledger
    if not ledger.is_available or ledger.data is None:
        _render_unavailable_ledger_banner(ledger)
        return

    data = ledger.data
    meta = data.get("run_metadata") or {}
    integrity = data.get("pipeline_integrity") or {}
    overall = str(integrity.get("overall_status", "UNKNOWN"))

    c1, c2, c3 = st.columns(3)
    with c1:
        st.markdown(kpi_card_html("Overall Status", overall, f"Schema v{integrity.get('ledger_schema_version', '—')}", "teal" if overall == "SUCCESS" else ("amber" if overall == "PARTIAL" else "red")), unsafe_allow_html=True)
    with c2:
        st.markdown(kpi_card_html("Completed Stages", f"{len(integrity.get('completed_stages') or [])} / 4", ", ".join(integrity.get("completed_stages") or []) or "none", "navy"), unsafe_allow_html=True)
    with c3:
        st.markdown(kpi_card_html("Timestamp (UTC)", str(meta.get("generated_at_utc", "—"))[:19].replace("T", " "), "Strict UTC offset (+00:00)", "teal"), unsafe_allow_html=True)

    st.markdown('<div class="ct-section-label">Run Metadata &amp; Fingerprints</div>', unsafe_allow_html=True)
    out_fps = integrity.get("output_artifact_fingerprints_sha256") or {}
    meta_rows = [
        ("Run ID (UUID)", meta.get("run_id", "—")),
        ("Pipeline Version", meta.get("pipeline_version", "—")),
    ]
    meta_html = "".join(
        f'<div class="ct-hash-row"><span class="ct-hash-key">{esc(k)}</span><span class="ct-hash-val">{esc(v)}</span></div>'
        for k, v in meta_rows
    )
    st.markdown(f'<div class="ct-card" style="margin-bottom:0.65rem;">{meta_html}</div>', unsafe_allow_html=True)

    fp_copy_rows: list[tuple[str, str | None]] = [
        ("Configuration SHA-256", meta.get("config_fingerprint_sha256")),
        ("Source Dataset SHA-256", meta.get("source_dataset_fingerprint_sha256")),
    ]
    for logical_label, digest in out_fps.items():
        fp_copy_rows.append((f"Output Artifact ({logical_label})", digest))
    st.iframe(
        fingerprint_copy_component_html(fp_copy_rows),
        height=max(145, 58 * len(fp_copy_rows) + 28),
    )
    st.markdown(callout_html("Fingerprint scope", str(integrity.get("integrity_note", "")), tone="navy"), unsafe_allow_html=True)

    # Three reconciliation tables: Ingestion, Normalization, Privacy
    ing_files = safe_get(data, "source_ingestion", "files", default=[])
    if ing_files:
        st.markdown('<div class="ct-section-label">1. Source Ingestion Reconciliation</div>', unsafe_allow_html=True)
        i_rows = [
            [
                (f.get("filename", "—"), "ct-mono", False),
                (format_int(f.get("rows_read")), "ct-num", False),
                (format_int(f.get("rows_accepted")), "ct-num", False),
                (format_int(f.get("rows_rejected")), "ct-num", False),
                ((f.get("sha256_fingerprint") or "—")[:16] + ("…" if f.get("sha256_fingerprint") else ""), "ct-mono", False),
                (badge_html("OK" if f.get("conservation_check_passed") else "FAIL", "teal" if f.get("conservation_check_passed") else "red"), "", True),
            ]
            for f in ing_files
        ]
        st.markdown(render_table_html([("File", ""), ("Read", "ct-num"), ("Accepted", "ct-num"), ("Rejected", "ct-num"), ("SHA-256", ""), ("Check", "")], i_rows), unsafe_allow_html=True)

    norm_tables = safe_get(data, "normalization", "tables", default=[])
    if norm_tables:
        st.markdown('<div class="ct-section-label">2. Normalization Reconciliation</div>', unsafe_allow_html=True)
        n_rows = [
            [
                (t.get("table_name", "—"), "ct-mono", False),
                (format_int(t.get("rows_in")), "ct-num", False),
                (format_int(t.get("rows_out")), "ct-num", False),
                (format_int(t.get("rows_rejected")), "ct-num", False),
                (badge_html("OK" if t.get("conservation_check_passed") else "FAIL", "teal" if t.get("conservation_check_passed") else "red"), "", True),
            ]
            for t in norm_tables
        ]
        st.markdown(render_table_html([("Table", ""), ("In", "ct-num"), ("Out", "ct-num"), ("Rejected", "ct-num"), ("Check", "")], n_rows), unsafe_allow_html=True)

    priv_rec = safe_get(data, "privacy", "table_reconciliation", default=[])
    if priv_rec:
        st.markdown('<div class="ct-section-label">3. Privacy Table Reconciliation (4 Minimal Records)</div>', unsafe_allow_html=True)
        p_rows = [
            [
                (r.get("norm_table", "—"), "ct-mono", False),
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
                    (rv.get("query_id", "—"), "ct-mono", False),
                    (badge_html(str(rv.get("sql_validation_status", "—")), status_tone(rv.get("sql_validation_status"))), "", True),
                    (badge_html(str(rv.get("independent_python_verification_status", "—")), status_tone(rv.get("independent_python_verification_status"))), "", True),
                    (str(rv.get("methods_agreed", "—")), "ct-mono", False),
                    (str(rv.get("suppressed", "—")), "ct-mono", False),
                    ("SUPPRESSED" if rv.get("suppressed") else format_int(rv.get("qualifying_patient_count")), "ct-num", False),
                ]],
            ),
            unsafe_allow_html=True,
        )

    st.markdown('<div class="ct-section-label">Validated Ledger JSON</div>', unsafe_allow_html=True)
    raw_json = json.dumps(data, indent=2)
    st.download_button(
        label="Download Validated Ledger JSON",
        data=raw_json,
        file_name="provenance_ledger.json",
        mime="application/json",
    )
    with st.expander("Inspect JSON Payload", expanded=False):
        st.code(raw_json, language="json")


def main() -> None:
    st.set_page_config(
        page_title="CohortProof — Clinical Provenance & Research Platform",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    st.markdown(CLINTRACE_CSS, unsafe_allow_html=True)

    ledger_path = st.session_state.get("ct_ledger_path", str(DEFAULT_PROVENANCE_LEDGER_PATH))
    api_url = st.session_state.get("ct_api_url", DEFAULT_API_BASE_URL)

    snapshot = load_dashboard_snapshot(
        ledger_path=Path(ledger_path),
        api_base_url=api_url,
    )
    page, refresh_clicked, new_ledger_path, new_api_url = _render_sidebar(
        snapshot,
        ledger_path,
        api_url,
    )
    if refresh_clicked or new_ledger_path != ledger_path or new_api_url != api_url:
        snapshot = load_dashboard_snapshot(
            ledger_path=Path(new_ledger_path),
            api_base_url=new_api_url,
        )

    if page == "Overview":
        _render_overview(snapshot)
    elif page == "Data Pipeline":
        _render_pipeline(snapshot)
    elif page == "Data Quality":
        _render_data_quality(snapshot)
    elif page == "Privacy Center":
        _render_privacy_center(snapshot)
    elif page == "Research Explorer":
        _render_research_explorer(snapshot, new_api_url)
    elif page == "Provenance Ledger":
        _render_provenance_ledger(snapshot)


if __name__ == "__main__":
    main()
