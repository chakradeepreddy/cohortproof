"""Meaningful, restrained Plotly visualizations for CohortProof.

Every chart consumes strictly validated public API payloads:
- `build_ingestion_volume_chart()` <- `GET /provenance` -> `ingestion_summary.files`
- `build_quality_actions_chart()` <- `GET /provenance` -> `normalization_summary.metrics`
- `build_aggregate_bar_chart()` <- `GET /aggregate/diagnoses|medications` -> `results`
- `build_lab_iqr_chart()` <- `GET /aggregate/labs` -> `results`
"""

from __future__ import annotations

import math
from typing import Any

import plotly.graph_objects as go

from dashboard.theme import PALETTE

# Subtle hover-only Plotly toolbar with zero logo or clutter.
PLOTLY_CHART_CONFIG: dict[str, Any] = {
    "displayModeBar": "hover",
    "displaylogo": False,
    "responsive": True,
    "modeBarButtonsToRemove": [
        "select2d",
        "lasso2d",
        "autoScale2d",
        "resetScale2d",
        "zoomIn2d",
        "zoomOut2d",
        "pan2d",
        "zoom2d",
    ],
}

_BASE_LAYOUT: dict[str, Any] = {
    "font": {"family": "IBM Plex Sans, -apple-system, sans-serif", "color": PALETTE["ink"], "size": 12},
    "paper_bgcolor": "rgba(0,0,0,0)",
    "plot_bgcolor": "#FFFFFF",
    "margin": {"l": 16, "r": 28, "t": 44, "b": 34},
    "hoverlabel": {
        "bgcolor": PALETTE["navy_950"],
        "font": {"color": "#FFFFFF", "family": "IBM Plex Mono, monospace", "size": 12},
        "bordercolor": PALETTE["navy_800"],
    },
}


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        numeric = float(value)
    except (OverflowError, TypeError, ValueError):
        return False
    return math.isfinite(numeric)


def build_ingestion_volume_chart(files: list[dict[str, Any]]) -> go.Figure | None:
    """Horizontal stacked bar chart of accepted vs rejected rows from `/provenance`."""
    if not isinstance(files, list) or not files:
        return None
    names: list[str] = []
    accepted: list[int] = []
    rejected: list[int] = []
    for f in files:
        if not isinstance(f, dict):
            continue
        r_acc = f.get("rows_accepted")
        r_rej = f.get("rows_rejected")
        if not _is_non_negative_int(r_acc) or not _is_non_negative_int(r_rej):
            continue
        names.append(str(f.get("table_name", "")).title())
        accepted.append(r_acc)
        rejected.append(r_rej)
    if not names or (sum(accepted) + sum(rejected)) == 0:
        return None

    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            y=names,
            x=accepted,
            name="Accepted",
            orientation="h",
            marker={"color": PALETTE["teal"], "line": {"width": 0}},
            hovertemplate="%{y}: %{x:,} accepted<extra></extra>",
        )
    )
    fig.add_trace(
        go.Bar(
            y=names,
            x=rejected,
            name="Rejected",
            orientation="h",
            marker={"color": PALETTE["amber"], "line": {"width": 0}},
            hovertemplate="%{y}: %{x:,} rejected<extra></extra>",
        )
    )
    fig.update_layout(
        **_BASE_LAYOUT,
        title={"text": "Ingestion Volume by Clinical Table", "font": {"size": 14, "color": PALETTE["navy_950"]}, "x": 0},
        barmode="stack",
        height=280,
        xaxis={
            "gridcolor": "#EEF1F5",
            "zeroline": False,
            "tickformat": ",",
            "title": "Records",
            "automargin": True,
        },
        yaxis={"autorange": "reversed", "gridcolor": "rgba(0,0,0,0)", "automargin": True},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "xanchor": "right", "x": 1},
    )
    return fig


def build_quality_actions_chart(metrics: dict[str, Any]) -> go.Figure | None:
    """Horizontal bar chart of normalization & data-quality actions from `/provenance`."""
    if not isinstance(metrics, dict) or not metrics:
        return None

    raw_sem = metrics.get("semantic_duplicate_variants_preserved")
    sem = raw_sem if isinstance(raw_sem, dict) else {}
    items = [
        ("Exact code med mapping", metrics.get("medication_exact_code_mapped_rows")),
        ("Rule-cleaned med names", metrics.get("medication_rule_cleaned_rows")),
        ("eGFR distinct definitions flagged", metrics.get("egfr_distinct_definition_flagged_rows")),
        ("Globulin ambiguous unit flagged", metrics.get("globulin_ambiguous_unit_flagged_rows")),
        ("Literal 'null' unit coerced", metrics.get("literal_null_unit_coerced_rows")),
        ("Ambiguous brand-only meds", metrics.get("medication_ambiguous_brand_only_rows")),
        ("Exact duplicates removed", metrics.get("exact_duplicates_removed")),
        ("Semantic med variants preserved", sem.get("medications")),
        ("Med STOP < START nulled", metrics.get("invalid_medication_stop_nulled_rows")),
        ("Synonymous units normalized", metrics.get("unit_synonym_normalized_rows")),
        ("Semantic obs variants preserved", sem.get("observations")),
        ("Condition STOP nulled", metrics.get("invalid_condition_stop_nulled_rows")),
        ("Patient death date nulled", metrics.get("invalid_patient_deathdate_nulled_rows")),
    ]
    non_zero = [(lbl, val) for lbl, val in items if _is_non_negative_int(val) and val > 0]
    if not non_zero:
        return None
    non_zero.sort(key=lambda pair: pair[1])

    labels = [pair[0] for pair in non_zero]
    counts = [pair[1] for pair in non_zero]
    colors = [
        PALETTE["amber"] if any(w in lbl.lower() for w in ("flagged", "ambiguous", "nulled", "removed", "literal"))
        else PALETTE["teal"]
        for lbl in labels
    ]

    fig = go.Figure(
        go.Bar(
            y=labels,
            x=counts,
            orientation="h",
            marker={"color": colors, "line": {"width": 0}},
            text=[f"{c:,}" for c in counts],
            textposition="outside",
            cliponaxis=False,
            hovertemplate="%{y}: %{x:,} rows<extra></extra>",
        )
    )
    max_count = max(counts)
    # Pad the log10 upper bound so outside numeric annotations never clip on narrow widths.
    log_upper = math.log10(max_count) + 1.05 if max_count > 0 else 1.0
    layout = {**_BASE_LAYOUT, "margin": {"l": 16, "r": 88, "t": 54, "b": 42}}

    fig.update_layout(
        **layout,
        title={
            "text": (
                "Normalization Actions & Quality Flags"
                "<br><span style='font-size:11px;color:#64748B;font-weight:400;'>"
                "Log₁₀ axis so small counts (e.g., 39–70) remain legible beside large mappings; labels show exact rows."
                "</span>"
            ),
            "font": {"size": 14, "color": PALETTE["navy_950"]},
            "x": 0,
        },
        height=max(320, 34 * len(labels) + 96),
        xaxis={
            "type": "log",
            "range": [0, log_upper],
            "gridcolor": "#EEF1F5",
            "zeroline": False,
            "title": "Affected rows (log₁₀ scale)",
            "automargin": True,
        },
        yaxis={"gridcolor": "rgba(0,0,0,0)", "automargin": True},
    )
    return fig


def build_aggregate_bar_chart(
    rows: list[dict[str, Any]],
    *,
    label_key: str,
    secondary_key: str | None = None,
    title: str,
    max_items: int = 12,
) -> go.Figure | None:
    """Clean horizontal bar chart of disclosed `/aggregate/*` distinct-patient counts."""
    if not isinstance(rows, list) or not rows:
        return None
    if not _is_non_negative_int(max_items) or max_items == 0:
        return None
    labels: list[str] = []
    counts: list[int] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        cnt = r.get("distinct_patient_count")
        if not _is_non_negative_int(cnt):
            continue
        base = str(r.get(label_key) or r.get(secondary_key or "", "Unmapped"))
        if len(base) > 42:
            base = base[:39] + "…"
        if secondary_key and r.get(secondary_key):
            label = f"{base} [{r.get(secondary_key)}]"
        else:
            label = base
        labels.append(label)
        counts.append(cnt)
        if len(labels) >= max_items:
            break
    if not labels:
        return None

    fig = go.Figure(
        go.Bar(
            y=labels,
            x=counts,
            orientation="h",
            marker={"color": PALETTE["navy_800"], "line": {"width": 0}},
            text=[f"{c:,}" for c in counts],
            textposition="outside",
            cliponaxis=False,
            hovertemplate="%{y}: %{x:,} distinct patients<extra></extra>",
        )
    )
    layout = {**_BASE_LAYOUT, "margin": {"l": 16, "r": 72, "t": 44, "b": 34}}
    fig.update_layout(
        **layout,
        title={"text": title, "font": {"size": 14, "color": PALETTE["navy_950"]}, "x": 0},
        height=max(260, 32 * len(labels) + 80),
        xaxis={"gridcolor": "#EEF1F5", "zeroline": False, "title": "Distinct patients (≥ threshold)", "automargin": True},
        yaxis={"autorange": "reversed", "gridcolor": "rgba(0,0,0,0)", "automargin": True},
    )
    return fig


def build_lab_iqr_chart(rows: list[dict[str, Any]]) -> go.Figure | None:
    """Plot robust P25–Median–P75 intervals and mean (never raw min/max) from `/aggregate/labs`."""
    if not isinstance(rows, list) or not rows:
        return None
    plottable: list[dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        p25 = r.get("p25_value")
        med = r.get("median_value")
        p75 = r.get("p75_value")
        if not (_is_finite_number(p25) and _is_finite_number(med) and _is_finite_number(p75)):
            continue
        if not (float(p25) <= float(med) <= float(p75)):
            continue
        plottable.append(r)
        if len(plottable) >= 10:
            break
    if not plottable:
        return None

    labels = [
        f"{str(r.get('description', r.get('observation_code', '')))[:26]} ({r.get('normalized_unit') or 'no unit'})"
        for r in plottable
    ]
    fig = go.Figure()
    for idx, r in enumerate(plottable):
        color = (
            PALETTE["amber"]
            if r.get("unit_quality_flag") in {"AMBIGUOUS_UNIT_LABEL", "DISTINCT_CLINICAL_DEFINITION"}
            else PALETTE["teal"]
        )
        fig.add_trace(
            go.Scatter(
                x=[float(r["p25_value"]), float(r["p75_value"])],
                y=[labels[idx], labels[idx]],
                mode="lines",
                line={"color": color, "width": 7},
                showlegend=(idx == 0),
                name="IQR (P25–P75)",
                hoverinfo="skip",
            )
        )
    fig.add_trace(
        go.Scatter(
            x=[float(r["median_value"]) for r in plottable],
            y=labels,
            mode="markers",
            name="Median",
            marker={"color": PALETTE["navy_950"], "size": 9, "symbol": "diamond"},
            hovertemplate="%{y}<br>Median: %{x}<extra></extra>",
        )
    )
    means = [float(r["mean_value"]) if _is_finite_number(r.get("mean_value")) else None for r in plottable]
    if any(m is not None for m in means):
        fig.add_trace(
            go.Scatter(
                x=means,
                y=labels,
                mode="markers",
                name="Mean",
                marker={"color": "#FFFFFF", "size": 7, "line": {"color": PALETTE["navy_800"], "width": 2}},
                hovertemplate="%{y}<br>Mean: %{x}<extra></extra>",
            )
        )

    fig.update_layout(
        **_BASE_LAYOUT,
        title={
            "text": "Disclosed Lab Distributions — Robust IQR & Median (Raw Min/Max Omitted)",
            "font": {"size": 14, "color": PALETTE["navy_950"]},
            "x": 0,
        },
        height=max(270, 36 * len(plottable) + 86),
        xaxis={"gridcolor": "#EEF1F5", "zeroline": False, "title": "Value (native/normalized unit — do not compare across units)", "automargin": True},
        yaxis={"autorange": "reversed", "gridcolor": "rgba(0,0,0,0)", "automargin": True},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "xanchor": "right", "x": 1},
    )
    return fig
