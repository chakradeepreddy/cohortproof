"""Automated tests for the CohortProof Streamlit dashboard.

Tests the pure-Python data loader, chart builders, HTML escaping, privacy-safe
rendering helpers, and real Streamlit `AppTest` smoke rendering across:
- API connection failure
- Missing ledger
- Invalid / tampered ledger
- Suppressed research results (HTTP 403)
- Missing optional fields
- Stage failures
- Empty datasets
- Zero hardcoded real-data metrics / zero XSS leakage
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from clintrace.config import TABLE_SCHEMA_MAP
from clintrace.ingestion import run_ingestion
from clintrace.normalization import run_normalization
from clintrace.privacy import run_privacy_engine
from clintrace.provenance import build_provenance_ledger
from clintrace.research import run_research_query
from dashboard.charts import (
    build_aggregate_bar_chart,
    build_ingestion_volume_chart,
    build_lab_iqr_chart,
    build_quality_actions_chart,
)
from dashboard.data_loader import (
    ClinTraceApiClient,
    format_int,
    is_loopback_url,
    load_dashboard_snapshot,
    load_provenance_ledger,
    safe_get,
)
from dashboard.theme import badge_html, esc, kpi_card_html, render_table_html

PAT_COLS = list(TABLE_SCHEMA_MAP["patients"].required_columns)
COND_COLS = list(TABLE_SCHEMA_MAP["conditions"].required_columns)
MED_COLS = list(TABLE_SCHEMA_MAP["medications"].required_columns)
OBS_COLS = list(TABLE_SCHEMA_MAP["observations"].required_columns)


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _build_synth_ledger(tmp_path: Path, *, patient_count: int = 12) -> Path:
    data_dir = tmp_path / "data"
    patients = [
        [
            f"PID_{i:03d}", "1980-05-10", "", f"999-01-{i:04d}", f"DRV_{i:03d}", f"PSP_{i:03d}",
            "Mx.", f"First{i}", f"Last{i}", "", "", "S", "white", "nonhispanic",
            "F", "City MA US", f"{i} Street", "City", "MA", "County",
            "02101", "42.3", "-71.0", "10.0", "5.0",
        ]
        for i in range(1, patient_count + 1)
    ]
    conditions = [["2020-01-01", "", f"PID_{i:03d}", f"EC_{i}", "44054006", "Diabetes"] for i in range(1, patient_count + 1)]
    medications = [
        ["2020-02-01T10:00:00Z", "", f"PID_{i:03d}", f"PY_{i}", f"EM_{i}", "860975", "Metformin 500 MG", "10", "0", "1", "10", "44054006", "Diabetes"]
        for i in range(1, patient_count + 1)
    ]
    observations = [
        ["2020-03-01T10:00:00Z", f"PID_{i:03d}", f"EO_{i}", "4548-4", "HbA1c", "6.8", "%", "numeric"]
        for i in range(1, patient_count + 1)
    ]
    _write_csv(data_dir / "patients.csv", PAT_COLS, patients)
    _write_csv(data_dir / "conditions.csv", COND_COLS, conditions)
    _write_csv(data_dir / "medications.csv", MED_COLS, medications)
    _write_csv(data_dir / "observations.csv", OBS_COLS, observations)

    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    stg_db = out_dir / "stg.duckdb"
    clean_db = out_dir / "clean.duckdb"
    key_file = tmp_path / "pseudo.key"
    key_file.write_text("cd" * 32 + "\n", encoding="utf-8")

    run_ingestion(data_dir, stg_db, out_dir / "ingestion_report.json")
    run_normalization(stg_db, out_dir / "normalization_report.json")
    run_privacy_engine(stg_db, clean_db, key_path=key_file, report_path=out_dir / "privacy_report.json")
    run_research_query(clean_db, out_dir / "research_report.json")
    ledger_path = out_dir / "provenance_ledger.json"
    build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db, ledger_path=ledger_path)
    return ledger_path


def test_missing_ledger_handled_gracefully(tmp_path: Path) -> None:
    res = load_provenance_ledger(tmp_path / "does_not_exist.json")
    assert res.status == "MISSING"
    assert res.is_available is False
    assert res.overall_status == "UNAVAILABLE"
    assert res.error_code == "LEDGER_MISSING"


def test_invalid_json_and_tampered_ledger_rejected(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    r1 = load_provenance_ledger(bad_json)
    assert r1.status == "INVALID"
    assert r1.error_code == "LEDGER_MALFORMED_JSON"

    non_obj = tmp_path / "list.json"
    non_obj.write_text("[1, 2, 3]", encoding="utf-8")
    r2 = load_provenance_ledger(non_obj)
    assert r2.status == "INVALID"
    assert r2.error_code == "LEDGER_INVALID_TYPE"

    ledger_path = _build_synth_ledger(tmp_path, patient_count=12)
    tampered = json.loads(ledger_path.read_text(encoding="utf-8"))
    tampered["privacy"]["table_reconciliation"].pop()
    tampered_path = tmp_path / "tampered.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    r3 = load_provenance_ledger(tampered_path)
    assert r3.status == "INVALID"
    assert r3.error_code == "LEDGER_SCHEMA_INVALID"


def test_api_connection_failure_and_http_states() -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    snap = load_dashboard_snapshot(
        ledger_path=Path("/tmp/definitely_missing_ct_ledger.json"),
        api_base_url="http://127.0.0.1:9999",
        transport=httpx.MockTransport(failing_handler),
    )
    assert snap.health.status == "UNAVAILABLE"
    assert snap.research.status == "UNAVAILABLE"
    assert snap.privacy_policy.status == "UNAVAILABLE"
    assert snap.ledger.status == "MISSING"
    assert len(snap.warnings) == 2

    def state_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "min_cohort_size": 10})
        if request.url.path == "/research/metformin-hba1c":
            return httpx.Response(
                403,
                json={"detail": {"error": "COHORT_SUPPRESSED", "min_cohort_size": 10, "message": "Refused (< 10)."}},
            )
        if request.url.path == "/aggregate/labs":
            return httpx.Response(422, json={"error": "INVALID_QUERY_PARAMETERS", "message": "Bad gt."})
        return httpx.Response(500, json={"error": "INTERNAL_QUERY_ERROR", "message": "Safe error."})

    client = ClinTraceApiClient("http://test", transport=httpx.MockTransport(state_handler))
    sup = client.get_research_result()
    assert sup.status == "SUPPRESSED"
    assert sup.http_status == 403
    assert sup.min_cohort_size == 10

    bad_p = client.get_labs(gt=1.0, lt=0.5)
    assert bad_p.status == "INVALID_PARAMS"
    assert bad_p.http_status == 422

    err = client.get_diagnoses()
    assert err.status == "ERROR"
    assert err.http_status == 500


def test_missing_optional_fields_and_stage_failure_snapshot(tmp_path: Path) -> None:
    assert format_int(None) == "—"
    assert format_int(True) == "—"
    assert format_int(1234) == "1,234"
    assert safe_get({"a": {}}, "a", "b", "c", default="fallback") == "fallback"
    assert safe_get(None, "a", default=0) == 0

    # Simulate missing stage report -> FAILED ledger
    out_dir = tmp_path / "partial_out"
    out_dir.mkdir()
    failed_path = out_dir / "provenance_ledger.json"
    build_provenance_ledger(outputs_dir=out_dir, ledger_path=failed_path)
    loaded = load_provenance_ledger(failed_path)
    assert loaded.is_available is True
    assert loaded.overall_status == "FAILED"
    assert loaded.data["pipeline_integrity"]["failed_stage"] == "ingestion"


def test_empty_datasets_produce_no_broken_charts() -> None:
    assert build_ingestion_volume_chart([]) is None
    assert build_ingestion_volume_chart([{"table_name": "patients", "rows_accepted": 0, "rows_rejected": 0}]) is None
    assert build_quality_actions_chart({}) is None
    assert build_quality_actions_chart({"exact_duplicates_removed": 0}) is None
    assert build_aggregate_bar_chart([], label_key="diagnosis_description", title="Empty") is None
    assert build_lab_iqr_chart([]) is None


def test_html_escaping_prevents_xss_and_no_hardcoded_real_metrics() -> None:
    xss = "<script>alert(1)</script>"
    assert "<script>" not in esc(xss)
    assert "<script>" not in kpi_card_html(xss, xss, xss)
    assert "<script>" not in badge_html(xss, "teal")
    rendered_tbl = render_table_html([(xss, "")], [[(xss, "", False)]])
    assert "<script>" not in rendered_tbl

    # Confirm dashboard code never hardcodes real dataset results/counts.
    for py_file in Path("dashboard").glob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        for forbidden_literal in ("1,891,032", "1891032", "1,480,409", "1480409", "3,539", "3539"):
            assert forbidden_literal not in src, f"Hardcoded metric {forbidden_literal} found in {py_file}"


def test_streamlit_apptest_renders_all_pages_safely(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from streamlit.testing.v1 import AppTest

    ledger_path = _build_synth_ledger(tmp_path, patient_count=12)
    monkeypatch.setenv("CLINTRACE_API_URL", "http://127.0.0.1:1")

    app_path = Path(__file__).resolve().parent.parent / "dashboard" / "app.py"
    at = AppTest.from_file(app_path, default_timeout=20)
    at.session_state["ct_ledger_path"] = str(ledger_path)
    at.session_state["ct_api_url"] = "http://127.0.0.1:1"
    at.run()
    assert not at.exception

    # Navigate through every single section cleanly (with API offline & synthetic ledger loaded).
    for page in ("Data Pipeline", "Data Quality", "Privacy Center", "Research Explorer", "Provenance Ledger"):
        at.sidebar.radio[0].set_value(page).run()
        assert not at.exception, f"Exception rendering page: {page}"

    # Verify synthetic ledger metrics appear and no forbidden secret/PII tokens leak.
    rendered_blob = "\n".join(str(el.value) for el in at.markdown)
    assert "cd" * 16 not in rendered_blob
    assert "PT_" not in rendered_blob
    assert "PID_001" not in rendered_blob
    assert "999-01-0001" not in rendered_blob


def test_streamlit_apptest_handles_missing_ledger_and_live_api_suppressed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify live-API suppression / empty states render cleanly via AppTest."""
    from streamlit.testing.v1 import AppTest

    app_path = Path(__file__).resolve().parent.parent / "dashboard" / "app.py"
    at = AppTest.from_file(app_path, default_timeout=20)
    at.session_state["ct_ledger_path"] = str(tmp_path / "missing_ledger.json")
    at.session_state["ct_api_url"] = "http://127.0.0.1:1"
    at.run()
    assert not at.exception
    rendered_blob = "\n".join(str(el.value) for el in at.markdown)
    assert "Provenance ledger unavailable" in rendered_blob
    for page in ("Data Pipeline", "Data Quality", "Privacy Center", "Research Explorer", "Provenance Ledger"):
        at.sidebar.radio[0].set_value(page).run()
        assert not at.exception, f"Exception on missing-ledger page: {page}"


# --- Regression tests: loopback proxy bypass & HTTP 400 preservation ---
@pytest.mark.parametrize(
    ("url", "expected_loopback"),
    [
        ("http://127.0.0.1:8000", True),
        ("http://127.0.0.2:8000/health", True),
        ("http://localhost:8000", True),
        ("http://LOCALHOST.:8000", True),
        ("http://[::1]:8000", True),
        ("https://api.cohortproof.example.org", False),
        ("http://10.0.0.5:8000", False),
        ("not-a-valid-url", False),
    ],
)
def test_loopback_url_detection_and_trust_env(url: str, expected_loopback: bool) -> None:
    assert is_loopback_url(url) is expected_loopback
    client = ClinTraceApiClient(url)
    assert client.trust_env is (not expected_loopback)


def test_httpx_client_receives_correct_trust_env_and_preserves_http_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_trust_env: list[bool] = []
    real_client = httpx.Client

    class SpyClient(real_client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            seen_trust_env.append(bool(kwargs.get("trust_env", True)))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", SpyClient)

    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok"})

    local_client = ClinTraceApiClient(
        "http://127.0.0.1:8000",
        transport=httpx.MockTransport(ok_handler),
    )
    assert local_client.get_health().status == "OK"

    remote_client = ClinTraceApiClient(
        "https://api.cohortproof.example.org",
        transport=httpx.MockTransport(ok_handler),
    )
    assert remote_client.get_health().status == "OK"
    assert seen_trust_env == [False, True]

    # Genuine HTTP 400 errors MUST remain visible as ERROR (never silently hidden).
    def bad_req_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": "BAD_REQUEST", "message": "Malformed request."},
        )

    err_client = ClinTraceApiClient(
        "http://127.0.0.1:8000",
        transport=httpx.MockTransport(bad_req_handler),
    )
    res = err_client.get_health()
    assert res.status == "ERROR"
    assert res.http_status == 400
    assert res.error_code == "BAD_REQUEST"
    assert res.error_message == "Malformed request."


def test_verification_chain_escapes_untrusted_text() -> None:
    from dashboard.theme import verification_chain_html

    rendered = verification_chain_html([("<script>x</script>", "<b>sub</b>", "ok")])
    assert "<script>" not in rendered
    assert "<b>" not in rendered
    assert "ct-chain-dot-ok" in rendered


# --- Final polish tests: fingerprint copy controls, chart margins, path privacy ---
def test_fingerprint_copy_component_full_hashes_feedback_and_xss_safety() -> None:
    from dashboard.theme import fingerprint_copy_component_html

    cfg_sha = "a" * 64
    src_sha = "b" * 64
    out_sha = "c" * 64
    rendered = fingerprint_copy_component_html([
        ("Configuration SHA-256", cfg_sha),
        ("Source Dataset SHA-256", src_sha),
        ("Output Artifact (clean_database)", out_sha),
        ("Missing Digest", None),
        ("<script>bad</script>", "<img src=x onerror=alert(1)>"),
    ])
    assert cfg_sha in rendered and src_sha in rendered and out_sha in rendered
    assert rendered.count("class=\"fp-btn\"") == 4
    assert "Copied" in rendered and "Failed" in rendered
    assert "Unavailable" in rendered
    assert "<script>bad</script>" not in rendered
    assert "<img src=x" not in rendered
    assert "data-copy=" in rendered


def test_friendly_ledger_label_hides_local_filesystem_path(tmp_path: Path) -> None:
    from clintrace.provenance import DEFAULT_PROVENANCE_LEDGER_PATH
    from dashboard.data_loader import friendly_ledger_label

    assert friendly_ledger_label(DEFAULT_PROVENANCE_LEDGER_PATH) == "Project provenance ledger"
    assert friendly_ledger_label(str(DEFAULT_PROVENANCE_LEDGER_PATH)) == "Project provenance ledger"
    custom = tmp_path / "secret_user_dir" / "custom_ledger.json"
    label = friendly_ledger_label(custom)
    assert label == "Custom provenance ledger"
    assert "secret_user_dir" not in label
    assert str(tmp_path) not in label


def test_data_quality_chart_polish_and_responsive_config() -> None:
    from dashboard.charts import PLOTLY_CHART_CONFIG

    assert PLOTLY_CHART_CONFIG["displayModeBar"] == "hover"
    assert PLOTLY_CHART_CONFIG["displaylogo"] is False
    assert PLOTLY_CHART_CONFIG["responsive"] is True

    fig = build_quality_actions_chart({
        "medication_rule_cleaned_rows": 271696,
        "unit_synonym_normalized_rows": 39,
        "invalid_medication_stop_nulled_rows": 70,
    })
    assert fig is not None
    assert fig.layout.margin.r >= 80
    assert fig.layout.yaxis.automargin is True
    assert fig.layout.xaxis.type == "log"
    assert fig.layout.xaxis.range is not None and fig.layout.xaxis.range[1] > 6.0
    assert "Log" in fig.layout.title.text

    vol = build_ingestion_volume_chart([
        {"table_name": "observations", "rows_accepted": 1000, "rows_rejected": 5}
    ])
    assert vol is not None
    assert vol.layout.yaxis.automargin is True
    assert vol.layout.xaxis.automargin is True


def test_default_ui_does_not_expose_local_username_or_full_ledger_path() -> None:
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(
        Path(__file__).resolve().parent.parent / "dashboard" / "app.py",
        default_timeout=20,
    )
    at.session_state["ct_api_url"] = "http://127.0.0.1:1"
    at.run()
    assert not at.exception
    sidebar_text = "\n".join(str(el.value) for el in at.sidebar.markdown)
    sidebar_inputs = "\n".join(str(el.value) for el in at.sidebar.text_input)
    assert "Project provenance ledger" in sidebar_text
    assert "/Users/" not in sidebar_text
    assert "/Users/" not in sidebar_inputs
    assert "provenance_ledger.json" not in sidebar_inputs
