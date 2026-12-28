"""Automated mocked-HTTP & AppTest suite for the CohortProof dashboard (Phase 10.2d).

Covers:
- API URL resolution priority (`CLINTRACE_API_URL` env -> `st.secrets` -> localhost default)
- Graceful handling of missing/inaccessible `st.secrets`
- URL normalization & invalid scheme / credential rejection (no secret echoing)
- Loopback (`8.0s`, `trust_env=False`) vs remote (`45.0s`, `trust_env=True`) timeouts & proxy behavior
- Backend unavailable, cold-start (`502`/`503`/`504` on remote vs local wording), timeout,
  HTTP `429` (`Retry-After`), HTTP `403` suppression, HTTP `422`, HTTP `400`, HTTP `500`
- `GET /provenance` valid, missing/`503`, `500`, malformed, and privacy-invariant violations
- `POST /demo/run-sample-pipeline` empty body, zero query params, success, busy (`409`),
  timeout (`504`), unavailable (`503`), failure (`500`), invalid payload
- Cache invalidation / nonce bump after successful demo execution
- Streamlit `AppTest` rendering across all six sections (offline, online, suppressed, demo flow)
- Zero direct DuckDB imports, zero local ledger reads, zero hardcoded real metrics, zero XSS/path leaks
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from clintrace.api_security import serialize_public_provenance, serialize_public_sample_result
from clintrace.config import TABLE_SCHEMA_MAP
from clintrace.ingestion import run_ingestion
from clintrace.normalization import run_normalization
from clintrace.privacy import run_privacy_engine
from clintrace.provenance import build_provenance_ledger
from clintrace.research import run_research_query
from clintrace.sample_demo import run_sample_pipeline
from dashboard.charts import (
    PLOTLY_CHART_CONFIG,
    build_aggregate_bar_chart,
    build_ingestion_volume_chart,
    build_lab_iqr_chart,
    build_quality_actions_chart,
)
from dashboard.data_loader import (
    FALLBACK_API_BASE_URL,
    LOOPBACK_DEMO_TIMEOUT,
    LOOPBACK_REQUEST_TIMEOUT,
    REMOTE_DEMO_TIMEOUT,
    REMOTE_REQUEST_TIMEOUT,
    CohortProofApiClient,
    demo_timeout_for_url,
    format_int,
    friendly_backend_mode,
    friendly_config_source_label,
    is_loopback_url,
    load_dashboard_snapshot,
    normalize_api_base_url,
    request_timeout_for_url,
    resolve_api_base_url,
    safe_get,
    validate_public_provenance_payload,
    validate_public_sample_payload,
)
from dashboard.theme import (
    badge_html,
    esc,
    fingerprint_copy_component_html,
    kpi_card_html,
    render_table_html,
    static_architecture_diagram_html,
    verification_chain_html,
)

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


def _build_public_provenance_fixture(tmp_path: Path, *, patient_count: int = 12) -> dict[str, Any]:
    """Generate a genuine `serialize_public_provenance()` payload from synthetic data."""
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
    raw_ledger = build_provenance_ledger(outputs_dir=out_dir, input_dir=data_dir, clean_db_path=clean_db, ledger_path=ledger_path)
    return serialize_public_provenance(raw_ledger)


# --- API URL resolution, normalization, timeout & proxy tests ---

def test_api_url_resolution_priority_and_fallbacks() -> None:
    # 1. Env var wins over secrets and default.
    r_env = resolve_api_base_url(
        env={"CLINTRACE_API_URL": " https://env.example.org/api/// "},
        secrets={"CLINTRACE_API_URL": "https://secret.example.org"},
    )
    assert r_env.is_valid is True
    assert r_env.source == "env"
    assert r_env.url == "https://env.example.org/api"

    # 2. Streamlit secret used when env var missing or blank.
    r_sec = resolve_api_base_url(
        env={"CLINTRACE_API_URL": "   "},
        secrets={"CLINTRACE_API_URL": "https://secret.example.org/"},
    )
    assert r_sec.is_valid is True
    assert r_sec.source == "secrets"
    assert r_sec.url == "https://secret.example.org"

    # 3. Default fallback when both missing.
    r_def = resolve_api_base_url(env={}, secrets={})
    assert r_def.is_valid is True
    assert r_def.source == "default"
    assert r_def.url == FALLBACK_API_BASE_URL

    # 4. Inaccessible secrets mapping falls back gracefully without crashing.
    class BrokenSecrets:
        def __contains__(self, item: object) -> bool:
            raise RuntimeError("secrets file missing")

    r_broken = resolve_api_base_url(env={}, secrets=BrokenSecrets())  # type: ignore[arg-type]
    assert r_broken.is_valid is True
    assert r_broken.source == "default"
    assert r_broken.url == FALLBACK_API_BASE_URL


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "ftp://api.example.org",
        "javascript:alert(1)",
        "https://user:supersecret@api.example.org",
        "https://api.example.org?token=topsecret",
        "https://api.example.org#frag",
        "https://api.example.org/has space",
        "not-a-url",
    ],
)
def test_invalid_api_urls_rejected_without_echoing_input(bad_url: str) -> None:
    url, err = normalize_api_base_url(bad_url)
    assert url is None
    assert isinstance(err, str) and len(err) > 0
    assert "supersecret" not in err
    assert "topsecret" not in err

    res = CohortProofApiClient(bad_url).get_health()
    assert res.status == "INVALID_CONFIG"
    assert res.error_code == "INVALID_API_URL"


@pytest.mark.parametrize(
    ("url", "expected_loopback", "expected_timeout", "expected_demo_timeout", "expected_mode"),
    [
        ("http://127.0.0.1:8000", True, LOOPBACK_REQUEST_TIMEOUT, LOOPBACK_DEMO_TIMEOUT, "Local backend"),
        ("http://127.0.0.2:8000/health", True, LOOPBACK_REQUEST_TIMEOUT, LOOPBACK_DEMO_TIMEOUT, "Local backend"),
        ("http://localhost:8000", True, LOOPBACK_REQUEST_TIMEOUT, LOOPBACK_DEMO_TIMEOUT, "Local backend"),
        ("http://LOCALHOST.:8000", True, LOOPBACK_REQUEST_TIMEOUT, LOOPBACK_DEMO_TIMEOUT, "Local backend"),
        ("http://[::1]:8000", True, LOOPBACK_REQUEST_TIMEOUT, LOOPBACK_DEMO_TIMEOUT, "Local backend"),
        ("https://api.cohortproof.example.org", False, REMOTE_REQUEST_TIMEOUT, REMOTE_DEMO_TIMEOUT, "Remote backend"),
        ("http://10.0.0.5:8000", False, REMOTE_REQUEST_TIMEOUT, REMOTE_DEMO_TIMEOUT, "Remote backend"),
    ],
)
def test_loopback_vs_remote_timeouts_and_proxy_policy(
    url: str,
    expected_loopback: bool,
    expected_timeout: float,
    expected_demo_timeout: float,
    expected_mode: str,
) -> None:
    assert is_loopback_url(url) is expected_loopback
    assert request_timeout_for_url(url) == expected_timeout
    assert demo_timeout_for_url(url) == expected_demo_timeout
    assert friendly_backend_mode(url) == expected_mode
    client = CohortProofApiClient(url)
    assert client.trust_env is (not expected_loopback)
    assert client.timeout == expected_timeout


def test_httpx_client_receives_correct_trust_env_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[bool, float]] = []
    real_client = httpx.Client

    class SpyClient(real_client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            timeout_val = kwargs.get("timeout")
            seen.append((bool(kwargs.get("trust_env", True)), float(timeout_val)))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", SpyClient)

    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok"})

    assert CohortProofApiClient("http://127.0.0.1:8000", transport=httpx.MockTransport(ok_handler)).get_health().status == "OK"
    assert CohortProofApiClient("https://api.cohortproof.example.org", transport=httpx.MockTransport(ok_handler)).get_health().status == "OK"
    assert seen == [(False, LOOPBACK_REQUEST_TIMEOUT), (True, REMOTE_REQUEST_TIMEOUT)]


# --- Error handling, cold starts, rate limits, suppression, HTTP 400 ---

def test_cold_start_timeout_and_http_error_states() -> None:
    def connect_err(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    def timeout_err(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    # Local connect error does NOT claim free-tier cold start.
    local_down = CohortProofApiClient("http://127.0.0.1:9999", transport=httpx.MockTransport(connect_err)).get_health()
    assert local_down.status == "UNAVAILABLE"
    assert local_down.is_cold_start_hint is False
    assert "waking up" not in (local_down.error_message or "").lower()

    # Remote connect/timeout/502/503 DO emit cold-start hint.
    remote_down = CohortProofApiClient("https://api.cohortproof.example.org", transport=httpx.MockTransport(connect_err)).get_health()
    assert remote_down.status == "UNAVAILABLE"
    assert remote_down.is_cold_start_hint is True
    assert "waking up" in (remote_down.error_message or "").lower()

    remote_to = CohortProofApiClient("https://api.cohortproof.example.org", transport=httpx.MockTransport(timeout_err)).get_health()
    assert remote_to.status == "TIMEOUT"
    assert remote_to.is_cold_start_hint is True

    # Remote generic 502 triggers cold-start hint; app-specific 503 PROVENANCE_UNAVAILABLE does not.
    def status_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(502, text="<html>Bad Gateway secret_stacktrace</html>")
        if request.url.path == "/provenance":
            return httpx.Response(503, json={"error": "PROVENANCE_UNAVAILABLE", "message": "Missing artifact."})
        if request.url.path == "/research/metformin-hba1c":
            return httpx.Response(429, headers={"Retry-After": "12"}, json={"error": "RATE_LIMITED", "message": "Slow down."})
        if request.url.path == "/aggregate/diagnoses":
            return httpx.Response(403, json={"detail": {"error": "COHORT_SUPPRESSED", "min_cohort_size": 10, "message": "Withheld."}})
        if request.url.path == "/aggregate/labs":
            return httpx.Response(422, json={"error": "INVALID_QUERY_PARAMETERS", "message": "Bad gt."})
        if request.url.path == "/aggregate/medications":
            return httpx.Response(400, json={"error": "BAD_REQUEST", "message": "Malformed."})
        return httpx.Response(500, json={"error": "INTERNAL_QUERY_ERROR", "message": "Safe error."})

    rc = CohortProofApiClient("https://api.cohortproof.example.org", transport=httpx.MockTransport(status_handler))
    h502 = rc.get_health()
    assert h502.status == "UNAVAILABLE" and h502.http_status == 502 and h502.is_cold_start_hint is True
    assert "secret_stacktrace" not in (h502.error_message or "")

    p503 = rc.get_provenance()
    assert p503.status == "UNAVAILABLE" and p503.error_code == "PROVENANCE_UNAVAILABLE" and p503.is_cold_start_hint is False

    r429 = rc.get_research_result()
    assert r429.status == "RATE_LIMITED" and r429.retry_after_seconds == 12 and "12 seconds" in (r429.error_message or "")

    d403 = rc.get_diagnoses(code="999")
    assert d403.status == "SUPPRESSED" and d403.min_cohort_size == 10

    l422 = rc.get_labs(gt=2.0, lt=1.0)
    assert l422.status == "INVALID_PARAMS"

    m400 = rc.get_medications()
    assert m400.status == "ERROR" and m400.http_status == 400 and m400.error_code == "BAD_REQUEST"


# --- GET /provenance contract & validation tests ---

def test_provenance_endpoint_validation_and_snapshot(tmp_path: Path) -> None:
    pub_prov = _build_public_provenance_fixture(tmp_path, patient_count=12)
    ok, err = validate_public_provenance_payload(pub_prov)
    assert ok is True and err is None

    # Reject anonymized=True violation.
    bad_anon = json.loads(json.dumps(pub_prov))
    bad_anon["privacy_summary"]["is_anonymized"] = True
    assert validate_public_provenance_payload(bad_anon)[0] is False

    # Reject suppressed research count leak.
    bad_sup = json.loads(json.dumps(pub_prov))
    bad_sup["research_verification"]["suppressed"] = True
    bad_sup["research_verification"]["qualifying_patient_count"] = 5
    assert validate_public_provenance_payload(bad_sup)[0] is False

    # Reject missing top-level field.
    bad_missing = json.loads(json.dumps(pub_prov))
    del bad_missing["fingerprints"]
    assert validate_public_provenance_payload(bad_missing)[0] is False

    def full_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "pipeline_version": "0.1.0", "min_cohort_size": 10})
        if request.url.path == "/privacy/policy":
            return httpx.Response(200, json={"min_cohort_size": 10, "omitted_sensitive_fields": ["SSN"]})
        if request.url.path == "/research/metformin-hba1c":
            return httpx.Response(200, json={"qualifying_patient_count": 12, "min_cohort_size": 10, "verification_agreed": True, "research_question": "Q?", "clinical_codes": {"HbA1c": "4548-4"}, "observational_disclaimer": "Obs."})
        if request.url.path == "/provenance":
            return httpx.Response(200, json=pub_prov)
        return httpx.Response(404)

    snap = load_dashboard_snapshot(
        api_base_url="http://127.0.0.1:8000",
        transport=httpx.MockTransport(full_handler),
    )
    assert snap.health.status == "OK"
    assert snap.provenance.status == "OK"
    assert snap.provenance.data == pub_prov
    assert snap.warnings == []

    # Invalid /provenance JSON payload fails closed cleanly.
    bad_client = CohortProofApiClient(
        "http://127.0.0.1:8000",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"partial": True})),
    )
    bad_res = bad_client.get_provenance()
    assert bad_res.status == "ERROR"
    assert bad_res.error_code == "INVALID_PROVENANCE_PAYLOAD"


# --- POST /demo/run-sample-pipeline client & validation tests ---

def test_sample_demo_request_is_empty_post_and_handles_all_statuses() -> None:
    raw_demo = run_sample_pipeline(timeout_seconds=25.0)
    public_demo = serialize_public_sample_result(raw_demo, min_cohort_size=10)
    assert validate_public_sample_payload(public_demo)[0] is True

    # Ensure tampered reference flag is rejected.
    bad_ref = json.loads(json.dumps(public_demo))
    bad_ref["is_reference_dataset"] = True
    assert validate_public_sample_payload(bad_ref)[0] is False

    captured: list[httpx.Request] = []

    def ok_demo(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=public_demo)

    res_ok = CohortProofApiClient("http://127.0.0.1:8000", transport=httpx.MockTransport(ok_demo)).run_sample_demo()
    assert res_ok.status == "OK"
    assert len(captured) == 1
    assert captured[0].method == "POST"
    assert captured[0].url.path == "/demo/run-sample-pipeline"
    assert captured[0].content == b""
    assert captured[0].url.query == b""

    # Error states: 409 busy, 504 timeout, 503 unavailable, 500 failed.
    for code, err_code, expected_status in (
        (409, "SAMPLE_RUN_BUSY", "BUSY"),
        (504, "SAMPLE_RUN_TIMEOUT", "TIMEOUT"),
        (503, "SAMPLE_RUN_UNAVAILABLE", "UNAVAILABLE"),
        (500, "SAMPLE_RUN_FAILED", "ERROR"),
    ):
        def err_handler(request: httpx.Request, c: int = code, ec: str = err_code) -> httpx.Response:
            return httpx.Response(c, json={"error": ec, "message": f"Mock {ec}."})

        out = CohortProofApiClient("https://api.cohortproof.example.org", transport=httpx.MockTransport(err_handler)).run_sample_demo()
        assert out.status == expected_status
        assert out.error_code == err_code
        assert out.http_status == code
        # App-specific 503/504 should not misreport as cold-start wake-up.
        assert out.is_cold_start_hint is False


# --- Empty charts, XSS escaping, privacy & static checks ---

def test_empty_datasets_and_chart_polish() -> None:
    assert build_ingestion_volume_chart([]) is None
    assert build_ingestion_volume_chart([{"table_name": "patients", "rows_accepted": 0, "rows_rejected": 0}]) is None
    assert build_quality_actions_chart({}) is None
    assert build_quality_actions_chart({"exact_duplicates_removed": 0}) is None
    assert build_aggregate_bar_chart([], label_key="diagnosis_description", title="Empty") is None
    assert build_lab_iqr_chart([]) is None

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
    assert "Log" in fig.layout.title.text


def test_html_escaping_static_diagram_and_no_local_or_hardcoded_leaks() -> None:
    xss = "<script>alert(1)</script>"
    assert "<script>" not in esc(xss)
    assert "<script>" not in kpi_card_html(xss, xss, xss)
    assert "<script>" not in badge_html(xss, "teal")
    assert "<script>" not in render_table_html([(xss, "")], [[(xss, "", False)]])
    assert "<script>" not in verification_chain_html([(xss, "<b>sub</b>", "ok")])

    arch_html = static_architecture_diagram_html()
    assert "not live telemetry" in arch_html.lower()
    for step in ("Source CSVs", "Ingestion", "Normalization", "Privacy Engine", "Research Query", "Provenance Ledger"):
        assert step in arch_html

    cfg_sha, src_sha, out_sha = "a" * 64, "b" * 64, "c" * 64
    fp_html = fingerprint_copy_component_html([
        ("Configuration SHA-256", cfg_sha),
        ("Source Dataset SHA-256", src_sha),
        ("Output Artifact (clean_database)", out_sha),
        ("Missing", None),
        (xss, "<img src=x onerror=alert(1)>"),
    ])
    assert cfg_sha in fp_html and src_sha in fp_html and out_sha in fp_html
    assert fp_html.count('class="fp-btn"') == 4
    assert "Copied" in fp_html and "Failed" in fp_html
    assert "<script>alert(1)</script>" not in fp_html and "<img src=x" not in fp_html

    # Confirm dashboard code has ZERO direct DuckDB/local-file/secret access or hardcoded metrics.
    for py_file in Path("dashboard").glob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        for forbidden_ref in (
            "import duckdb",
            "provenance_ledger.json",
            "clintrace_clean.duckdb",
            "clintrace_staging.duckdb",
            "pseudonym.key",
            "CLINTRACE_PSEUDO_KEY",
            "CLINTRACE_ARTIFACT_TOKEN",
            "load_provenance_ledger",
            "1,891,032",
            "1891032",
            "1,480,409",
            "1480409",
            "3,539",
            "3539",
        ):
            assert forbidden_ref not in src, f"Forbidden token '{forbidden_ref}' found in {py_file}"

    assert friendly_config_source_label("env") == "Environment variable"
    assert friendly_config_source_label("secrets") == "Streamlit secret"
    assert format_int(None) == "—"
    assert format_int(True) == "—"
    assert format_int(1234) == "1,234"
    assert safe_get({"a": {}}, "a", "b", default="x") == "x"


# --- Streamlit AppTest full multi-page & demo workflow tests ---

def test_streamlit_apptest_offline_renders_all_pages_without_local_paths() -> None:
    from streamlit.testing.v1 import AppTest

    app_path = Path(__file__).resolve().parent.parent / "dashboard" / "app.py"
    at = AppTest.from_file(app_path, default_timeout=20)
    at.session_state["ct_custom_api_url"] = "http://127.0.0.1:1"
    at.run()
    assert not at.exception

    sidebar_text = "\n".join(str(el.value) for el in at.sidebar.markdown)
    sidebar_inputs = "\n".join(str(el.value) for el in at.sidebar.text_input)
    assert "OFFLINE" in sidebar_text
    assert "/Users/" not in sidebar_text
    assert "/Users/" not in sidebar_inputs
    assert "provenance_ledger.json" not in sidebar_text
    assert "provenance_ledger.json" not in sidebar_inputs

    for page in ("Data Pipeline", "Data Quality", "Privacy Center", "Research Explorer", "Provenance Ledger"):
        at.sidebar.radio[0].set_value(page).run()
        assert not at.exception, f"Exception rendering offline page: {page}"


def test_streamlit_apptest_online_all_pages_and_demo_refresh_nonce(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from streamlit.testing.v1 import AppTest

    pub_prov = _build_public_provenance_fixture(tmp_path, patient_count=12)
    raw_demo = run_sample_pipeline(timeout_seconds=25.0)
    public_demo = serialize_public_sample_result(raw_demo, min_cohort_size=10)

    def mock_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/health":
            return httpx.Response(200, json={"status": "ok", "pipeline_version": "0.1.0", "database_mode": "read_only", "is_anonymized": False, "min_cohort_size": 10})
        if path == "/privacy/policy":
            return httpx.Response(200, json={
                "min_cohort_size": 10,
                "omitted_sensitive_fields": ["Original patient/encounter/payer IDs", "SSN"],
                "cumulative_query_risk_summary": "Overlapping queries can still carry differencing risk.",
            })
        if path == "/research/metformin-hba1c":
            return httpx.Response(200, json={
                "research_question": "How many adult T2D patients had HbA1c > 5.7% after first metformin?",
                "clinical_codes": {"type_2_diabetes": "44054006", "metformin": "860975", "hba1c": "4548-4"},
                "qualifying_patient_count": 12,
                "verification_agreed": True,
                "min_cohort_size": 10,
                "observational_disclaimer": "Observational association only.",
            })
        if path == "/provenance":
            return httpx.Response(200, json=pub_prov)
        if path == "/demo/run-sample-pipeline" and request.method == "POST":
            assert request.content == b""
            assert request.url.query == b""
            return httpx.Response(200, json=public_demo)
        if path == "/aggregate/diagnoses":
            return httpx.Response(200, json={"results": [{"diagnosis_code": "44054006", "diagnosis_description": "Diabetes", "distinct_patient_count": 12, "record_count": 12}]})
        if path == "/aggregate/medications":
            return httpx.Response(200, json={"results": [{"medication_code": "860975", "generic_name": "metformin", "mapping_method": "EXACT_CODE_MAP", "distinct_patient_count": 12, "record_count": 12}]})
        if path == "/aggregate/labs":
            return httpx.Response(200, json={"results": [{"observation_code": "4548-4", "description": "HbA1c", "normalized_unit": "%", "unit_quality_flag": "STANDARD", "include_in_combined_unit_agg": True, "distinct_patient_count": 12, "observation_count": 12, "p25_value": 6.0, "median_value": 6.8, "p75_value": 7.4, "mean_value": 6.7}]})
        return httpx.Response(404)

    real_client = httpx.Client

    class MockedHttpClient(real_client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(mock_handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", MockedHttpClient)
    monkeypatch.setenv("CLINTRACE_API_URL", "https://api.cohortproof.example.org")

    app_path = Path(__file__).resolve().parent.parent / "dashboard" / "app.py"
    at = AppTest.from_file(app_path, default_timeout=25)
    at.run()
    assert not at.exception

    # Click the Run Synthetic Pipeline Demo button and confirm cache nonce bumps.
    before_nonce = int(at.session_state["ct_cache_nonce"]) if "ct_cache_nonce" in at.session_state else 0
    demo_btn = [b for b in at.button if b.key == "ct_run_demo_btn"][0]
    demo_btn.click().run()
    assert not at.exception
    assert int(at.session_state["ct_cache_nonce"]) == before_nonce + 1

    overview_md = "\n".join(str(el.value) for el in at.markdown)
    assert "SYNTHETIC DEMO RUN" in overview_md
    assert "NOT REFERENCE DATASET" in overview_md
    assert "PT_" not in overview_md
    assert "PID_001" not in overview_md
    assert "999-01-0001" not in overview_md

    for page in ("Data Pipeline", "Data Quality", "Privacy Center", "Research Explorer", "Provenance Ledger"):
        at.sidebar.radio[0].set_value(page).run()
        assert not at.exception, f"Exception rendering online page: {page}"
        page_md = "\n".join(str(el.value) for el in at.markdown)
        assert "PT_" not in page_md
        assert "PID_001" not in page_md
        assert "cd" * 16 not in page_md


# --- Phase 10.2d audit correction regression tests ---

@pytest.mark.parametrize("raw_val", ["nan", "NaN", "inf", "+inf", "-inf", "Infinity", "-Infinity", "abc"])
def test_lab_gt_filter_rejects_non_finite_and_invalid_values(raw_val: str) -> None:
    from dashboard.app import _parse_optional_finite_float

    val, err = _parse_optional_finite_float(raw_val)
    assert val is None
    assert isinstance(err, str) and len(err) > 0


def test_lab_gt_filter_accepts_blank_and_finite_float() -> None:
    from dashboard.app import _parse_optional_finite_float

    assert _parse_optional_finite_float("") == (None, None)
    assert _parse_optional_finite_float("   ") == (None, None)
    assert _parse_optional_finite_float("5.7") == (5.7, None)
    assert _parse_optional_finite_float(" 0 ") == (0.0, None)


def test_lab_gt_non_finite_values_blocked_before_api_call_in_apptest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from streamlit.testing.v1 import AppTest

    pub_prov = _build_public_provenance_fixture(tmp_path, patient_count=12)
    lab_calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "pipeline_version": "0.1.0", "min_cohort_size": 10})
        if request.url.path == "/privacy/policy":
            return httpx.Response(200, json={"min_cohort_size": 10, "omitted_sensitive_fields": ["SSN"]})
        if request.url.path == "/research/metformin-hba1c":
            return httpx.Response(200, json={
                "research_question": "Q?",
                "clinical_codes": {"HbA1c": "4548-4"},
                "qualifying_patient_count": 12,
                "verification_agreed": True,
                "min_cohort_size": 10,
                "observational_disclaimer": "Obs.",
            })
        if request.url.path == "/provenance":
            return httpx.Response(200, json=pub_prov)
        if request.url.path == "/aggregate/diagnoses":
            return httpx.Response(200, json={"results": []})
        if request.url.path == "/aggregate/medications":
            return httpx.Response(200, json={"results": []})
        if request.url.path == "/aggregate/labs":
            lab_calls.append(request)
            return httpx.Response(200, json={"results": []})
        return httpx.Response(404)

    real_client = httpx.Client

    class SpyHttpClient(real_client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", SpyHttpClient)
    monkeypatch.setenv("CLINTRACE_API_URL", "https://audit-finite.cohortproof.example.org")

    app_path = Path(__file__).resolve().parent.parent / "dashboard" / "app.py"
    at = AppTest.from_file(app_path, default_timeout=25)
    at.run()
    assert not at.exception
    # Freshness wording must be neutral API SNAPSHOT, never session-state LIVE/CACHED.
    ov_md = "\n".join(str(el.value) for el in at.markdown)
    assert "API SNAPSHOT" in ov_md
    assert "Fetched:" in ov_md
    assert "CACHED (60s TTL)" not in ov_md

    at.sidebar.radio[0].set_value("Research Explorer").run()
    assert not at.exception
    initial_lab_calls = len(lab_calls)

    for bad_gt in ("nan", "inf", "-inf"):
        gt_input = [ti for ti in at.text_input if ti.key == "lab_gt"][0]
        gt_input.set_value(bad_gt).run()
        assert not at.exception
        assert len(lab_calls) == initial_lab_calls
        page_md = "\n".join(str(el.value) for el in at.markdown)
        assert "Invalid filter" in page_md
        assert "finite number" in page_md

    gt_input = [ti for ti in at.text_input if ti.key == "lab_gt"][0]
    gt_input.set_value("5.7").run()
    assert not at.exception
    assert len(lab_calls) == initial_lab_calls + 1
    assert "gt=5.7" in str(lab_calls[-1].url)


def test_strict_public_provenance_rejects_injected_pii_and_nested_fields(tmp_path: Path) -> None:
    base = _build_public_provenance_fixture(tmp_path, patient_count=12)
    assert validate_public_provenance_payload(base)[0] is True

    def mutated(fn: Any) -> dict[str, Any]:
        clone = json.loads(json.dumps(base))
        fn(clone)
        return clone

    invalid_cases = [
        # Top-level unexpected identifiers / records
        mutated(lambda d: d.update({"patient_id": "PID_001"})),
        mutated(lambda d: d.update({"patient_pseudo_id": "PT_deadbeef"})),
        mutated(lambda d: d.update({"patients": [{"ssn": "999-01-0001"}]})),
        mutated(lambda d: d.update({"run_id": "00000000-0000-0000-0000-000000000000"})),
        # Nested unexpected fields across every section
        mutated(lambda d: d["fingerprints"].update({"secret_key_sha256": "a" * 64})),
        mutated(lambda d: d["fingerprints"]["output_artifacts_sha256"].update({"staging_db": "b" * 64})),
        mutated(lambda d: d["non_secret_config"].update({"db_path": "/tmp/secret.duckdb"})),
        mutated(lambda d: d["ingestion_summary"].update({"raw_path": "/Users/alice/data"})),
        mutated(lambda d: d["ingestion_summary"]["files"][0].update({"filename": "patients.csv"})),
        mutated(lambda d: d["ingestion_summary"]["files"][0]["rejection_counts_by_reason"].update({"PATIENT_PID_001": 1})),
        mutated(lambda d: d["normalization_summary"].update({"extra": 1})),
        mutated(lambda d: d["normalization_summary"]["tables"][0].update({"sample_row": {"id": "1"}})),
        mutated(lambda d: d["normalization_summary"]["metrics"].update({"debug_note": "raw"})),
        mutated(lambda d: d["privacy_summary"].update({"patient_map": {"PID_001": "PT_1234"}})),
        mutated(lambda d: d["privacy_summary"]["table_reconciliation"][0].update({"columns_removed": ["ssn"]})),
        mutated(lambda d: d["research_verification"].update({"patient_pseudo_ids": ["PT_1"]})),
        # Type confusion / invariant violations
        mutated(lambda d: d["ingestion_summary"]["files"][0].update({"rows_read": True})),
        mutated(lambda d: d["non_secret_config"].update({"min_cohort_size": True})),
        mutated(lambda d: d["non_secret_config"].update({"hba1c_strict_threshold": float("nan")})),
        mutated(lambda d: d.update({"generated_at_utc": "2026-12-28T08:30:00+05:30"})),
        mutated(lambda d: d["fingerprints"].update({"config_sha256": "not-a-sha"})),
        mutated(lambda d: d["research_verification"].update({"suppressed": False, "qualifying_patient_count": 5})),
    ]
    for case in invalid_cases:
        ok, err = validate_public_provenance_payload(case)
        assert ok is False, f"Expected rejection for malformed provenance payload, got ok=True"
        assert isinstance(err, str) and len(err) > 0


def test_rejected_provenance_payload_not_displayed_or_downloadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from streamlit.testing.v1 import AppTest

    tampered_prov = _build_public_provenance_fixture(tmp_path, patient_count=12)
    tampered_prov["patient_records"] = [{"patient_pseudo_id": "PT_LEAKED_999", "ssn": "999-99-9999"}]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "pipeline_version": "0.1.0", "min_cohort_size": 10})
        if request.url.path == "/privacy/policy":
            return httpx.Response(200, json={"min_cohort_size": 10, "omitted_sensitive_fields": ["SSN"]})
        if request.url.path == "/research/metformin-hba1c":
            return httpx.Response(200, json={
                "research_question": "Q?",
                "clinical_codes": {"HbA1c": "4548-4"},
                "qualifying_patient_count": 12,
                "verification_agreed": True,
                "min_cohort_size": 10,
                "observational_disclaimer": "Obs.",
            })
        if request.url.path == "/provenance":
            return httpx.Response(200, json=tampered_prov)
        return httpx.Response(404)

    real_client = httpx.Client

    class MockClient(real_client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", MockClient)
    monkeypatch.setenv("CLINTRACE_API_URL", "https://audit-reject.cohortproof.example.org")

    app_path = Path(__file__).resolve().parent.parent / "dashboard" / "app.py"
    at = AppTest.from_file(app_path, default_timeout=25)
    at.run()
    at.sidebar.radio[0].set_value("Provenance Ledger").run()
    assert not at.exception
    page_md = "\n".join(str(el.value) for el in at.markdown)
    assert "Provenance endpoint unavailable" in page_md
    assert "PT_LEAKED_999" not in page_md
    assert "999-99-9999" not in page_md
    assert len(at.get("download_button")) == 0


def test_defensive_chart_input_validation() -> None:
    # Ingestion volume chart rejects strings, booleans, negative ints, NaN, inf.
    assert build_ingestion_volume_chart([
        {"table_name": "patients", "rows_accepted": True, "rows_rejected": 0},
        {"table_name": "conditions", "rows_accepted": -5, "rows_rejected": 0},
        {"table_name": "medications", "rows_accepted": "100", "rows_rejected": 0},
        {"table_name": "observations", "rows_accepted": float("nan"), "rows_rejected": 0},
        {"table_name": "other", "rows_accepted": float("inf"), "rows_rejected": 0},
    ]) is None

    # Quality actions chart rejects booleans, floats, strings, negatives, non-dict sem.
    assert build_quality_actions_chart({
        "medication_exact_code_mapped_rows": True,
        "medication_rule_cleaned_rows": -10,
        "exact_duplicates_removed": "42",
        "globulin_ambiguous_unit_flagged_rows": float("nan"),
        "egfr_distinct_definition_flagged_rows": float("inf"),
        "unit_synonym_normalized_rows": 3.5,
        "semantic_duplicate_variants_preserved": "not-a-dict",
    }) is None

    # Aggregate bar chart rejects booleans, strings, negatives, floats.
    assert build_aggregate_bar_chart(
        [
            {"diagnosis_description": "A", "distinct_patient_count": True},
            {"diagnosis_description": "B", "distinct_patient_count": -1},
            {"diagnosis_description": "C", "distinct_patient_count": "12"},
            {"diagnosis_description": "D", "distinct_patient_count": 12.5},
        ],
        label_key="diagnosis_description",
        title="Bad",
    ) is None

    # Lab IQR chart rejects bools, NaN, inf, strings, and invalid quantile ordering.
    assert build_lab_iqr_chart([
        {"description": "Bool", "p25_value": False, "median_value": 1, "p75_value": 2},
        {"description": "NaN", "p25_value": float("nan"), "median_value": 1, "p75_value": 2},
        {"description": "Inf", "p25_value": 1, "median_value": 2, "p75_value": float("inf")},
        {"description": "Str", "p25_value": "1", "median_value": "2", "p75_value": "3"},
        {"description": "Order1", "p25_value": 5, "median_value": 4, "p75_value": 6},
        {"description": "Order2", "p25_value": 5, "median_value": 7, "p75_value": 6},
    ]) is None

    # Valid row mixed with malformed rows renders cleanly, dropping bad mean_value.
    fig = build_lab_iqr_chart([
        {"description": "BadOrder", "p25_value": 8, "median_value": 6, "p75_value": 7, "mean_value": 6.5},
        {"description": "ValidHbA1c", "normalized_unit": "%", "p25_value": 5.5, "median_value": 6.2, "p75_value": 7.1, "mean_value": float("nan")},
    ])
    assert fig is not None
    # Only the IQR line + median marker traces (bad NaN mean omitted).
    assert len(fig.data) == 2


# --- Final Phase 10.2d audit tests: OverflowError safety & strict sample validation ---

def test_finite_helpers_handle_oversized_python_integers_safely(tmp_path: Path) -> None:
    from dashboard.charts import _is_finite_number
    from dashboard.data_loader import _is_finite_float_scalar

    huge = 10**10000
    for helper in (_is_finite_float_scalar, _is_finite_number):
        assert helper(huge) is False
        assert helper(-huge) is False
        assert helper(True) is False
        assert helper(False) is False
        assert helper("5.7") is False
        assert helper(float("nan")) is False
        assert helper(float("inf")) is False
        assert helper(float("-inf")) is False
        assert helper(0) is True
        assert helper(42) is True
        assert helper(5.7) is True
        assert helper(-3.25) is True

    # Provenance validation cleanly rejects oversized numeric threshold (no OverflowError).
    prov = _build_public_provenance_fixture(tmp_path, patient_count=12)
    prov["non_secret_config"]["hba1c_strict_threshold"] = huge
    ok, err = validate_public_provenance_payload(prov)
    assert ok is False
    assert isinstance(err, str) and len(err) > 0

    # Chart safely omits oversized observation and still plots valid observation.
    assert build_lab_iqr_chart([
        {"description": "HugeObs", "p25_value": 1, "median_value": 2, "p75_value": huge},
    ]) is None
    fig = build_lab_iqr_chart([
        {"description": "HugeObs", "p25_value": 1, "median_value": 2, "p75_value": huge, "mean_value": 10},
        {"description": "NormalHbA1c", "normalized_unit": "%", "p25_value": 5.6, "median_value": 6.4, "p75_value": 7.2, "mean_value": huge},
    ])
    assert fig is not None
    assert len(fig.data) == 2


def test_strict_public_sample_payload_rejects_injected_fields_and_invalid_values() -> None:
    raw_demo = run_sample_pipeline(timeout_seconds=25.0)
    base = serialize_public_sample_result(raw_demo, min_cohort_size=10)
    assert validate_public_sample_payload(base)[0] is True

    def mutated(fn: Any) -> dict[str, Any]:
        clone = json.loads(json.dumps(base))
        fn(clone)
        return clone

    # Nullable normalization metrics must remain valid when null.
    nullable_ok = mutated(lambda d: d["normalization_summary"].update({
        "invalid_medication_stop_nulled_rows": None,
        "globulin_ambiguous_unit_flagged_rows": None,
        "literal_null_unit_coerced_rows": None,
    }))
    assert validate_public_sample_payload(nullable_ok)[0] is True

    invalid_cases = [
        # Unexpected keys at top level & every nested object (including PT_ pseudonym & patient record)
        mutated(lambda d: d.update({"patient_records": [{"patient_id": "PID_001", "ssn": "999-01-0001"}]})),
        mutated(lambda d: d.update({"patient_pseudo_ids": ["PT_deadbeef01234567"]})),
        mutated(lambda d: d.update({"raw_path": "/Users/alice/tmp"})),
        mutated(lambda d: d["research_result"].update({"patient_pseudo_id": "PT_deadbeef"})),
        mutated(lambda d: d["ingestion_summary"].update({"debug": "raw_csv_line"})),
        mutated(lambda d: d["normalization_summary"].update({"patient_id": "PID_001"})),
        mutated(lambda d: d["privacy_summary"].update({"ssn": "999-01-0001"})),
        mutated(lambda d: d["privacy_summary"]["table_reconciliation"][0].update({"extra_col": "x"})),
        mutated(lambda d: d["provenance_summary"].update({"extra_nested": 1})),
        # Missing required key
        mutated(lambda d: d.pop("provenance_summary")),
        # Invalid identity / mode / status constants
        mutated(lambda d: d.update({"run_mode": "REFERENCE_DATA"})),
        mutated(lambda d: d.update({"is_reference_dataset": True})),
        mutated(lambda d: d.update({"privacy_key_source": "disk_key"})),
        mutated(lambda d: d.update({"status": "UNKNOWN"})),
        # Malformed duration (bool, negative, NaN, Inf, -Inf, oversized int)
        mutated(lambda d: d.update({"duration_seconds": True})),
        mutated(lambda d: d.update({"duration_seconds": -0.1})),
        mutated(lambda d: d.update({"duration_seconds": float("nan")})),
        mutated(lambda d: d.update({"duration_seconds": float("inf")})),
        mutated(lambda d: d.update({"duration_seconds": float("-inf")})),
        mutated(lambda d: d.update({"duration_seconds": 10**10000})),
        # Booleans as counts & negative counts
        mutated(lambda d: d["ingestion_summary"].update({"total_rows_read": True})),
        mutated(lambda d: d["ingestion_summary"].update({"total_rows_rejected": -1})),
        mutated(lambda d: d["normalization_summary"].update({"total_rows_out": False})),
        mutated(lambda d: d["normalization_summary"].update({"invalid_medication_stop_nulled_rows": -2})),
        mutated(lambda d: d["privacy_summary"].update({"patients_pseudonymized": True})),
        mutated(lambda d: d["privacy_summary"]["table_reconciliation"][0].update({"norm_rows": -5})),
        mutated(lambda d: d["privacy_summary"]["table_reconciliation"][0].update({"norm_table": "unknown_table"})),
        # Invalid privacy metadata
        mutated(lambda d: d["privacy_summary"].update({"classification": "anonymized"})),
        mutated(lambda d: d["privacy_summary"].update({"is_anonymized": True})),
        mutated(lambda d: d["privacy_summary"].update({"pseudonym_algorithm": "MD5"})),
        # Threshold & suppression violations
        mutated(lambda d: d["research_result"].update({"min_cohort_size": 9})),
        mutated(lambda d: d["research_result"].update({"suppressed": True, "qualifying_patient_count": 12})),
        mutated(lambda d: d["research_result"].update({"suppressed": False, "qualifying_patient_count": 5})),
        mutated(lambda d: d["research_result"].update({"qualifying_patient_count": True})),
    ]
    for case in invalid_cases:
        ok, err = validate_public_sample_payload(case)
        assert ok is False, "Expected strict sample validation rejection"
        assert isinstance(err, str) and len(err) > 0


# --- Fail-closed unhashable JSON enum regression tests ---

@pytest.mark.parametrize("bad_enum", [[], {}, ["SUCCESS"], {"status": "SUCCESS"}])
def test_validators_reject_unhashable_json_enum_values_without_raising(
    tmp_path: Path,
    bad_enum: Any,
) -> None:
    prov_base = _build_public_provenance_fixture(tmp_path, patient_count=12)
    assert validate_public_provenance_payload(prov_base)[0] is True

    def mutate_prov(fn: Any) -> dict[str, Any]:
        clone = json.loads(json.dumps(prov_base))
        fn(clone)
        return clone

    prov_cases = [
        mutate_prov(lambda d: d.update({"overall_status": bad_enum})),
        mutate_prov(lambda d: d.update({"completed_stages": [bad_enum]})),
        mutate_prov(lambda d: d.update({"failed_stage": bad_enum})),
        mutate_prov(lambda d: d.update({"safe_error_category": bad_enum})),
        mutate_prov(lambda d: d["ingestion_summary"].update({"stage_status": bad_enum})),
        mutate_prov(lambda d: d["ingestion_summary"]["files"][0].update({"table_name": bad_enum})),
        mutate_prov(lambda d: d["normalization_summary"].update({"stage_status": bad_enum})),
        mutate_prov(lambda d: d["normalization_summary"]["tables"][0].update({"table_name": bad_enum})),
        mutate_prov(lambda d: d["privacy_summary"].update({"stage_status": bad_enum})),
        mutate_prov(lambda d: d["privacy_summary"]["table_reconciliation"][0].update({"norm_table": bad_enum})),
        mutate_prov(lambda d: d["research_verification"].update({"stage_status": bad_enum})),
        mutate_prov(lambda d: d["research_verification"].update({"sql_validation_status": bad_enum})),
        mutate_prov(lambda d: d["research_verification"].update({"independent_python_verification_status": bad_enum})),
    ]
    for case in prov_cases:
        ok, err = validate_public_provenance_payload(case)
        assert ok is False
        assert isinstance(err, str) and len(err) > 0

    raw_demo = run_sample_pipeline(timeout_seconds=25.0)
    sample_base = serialize_public_sample_result(raw_demo, min_cohort_size=10)
    assert validate_public_sample_payload(sample_base)[0] is True

    def mutate_sample(fn: Any) -> dict[str, Any]:
        clone = json.loads(json.dumps(sample_base))
        fn(clone)
        return clone

    sample_cases = [
        mutate_sample(lambda d: d.update({"status": bad_enum})),
        mutate_sample(lambda d: d["research_result"].update({"sql_validation_status": bad_enum})),
        mutate_sample(lambda d: d["research_result"].update({"independent_python_verification_status": bad_enum})),
        mutate_sample(lambda d: d["privacy_summary"]["table_reconciliation"][0].update({"norm_table": bad_enum})),
        # Malformed nested provenance_summary inside otherwise valid sample payload
        mutate_sample(lambda d: d["provenance_summary"].update({"overall_status": bad_enum})),
        mutate_sample(lambda d: d["provenance_summary"]["research_verification"].update({"sql_validation_status": bad_enum})),
    ]
    for case in sample_cases:
        ok, err = validate_public_sample_payload(case)
        assert ok is False
        assert isinstance(err, str) and len(err) > 0


# --- Visual redesign asset & accessibility checks ---

def test_local_svg_brand_assets_and_reduced_motion_css() -> None:
    import xml.etree.ElementTree as ET
    from dashboard.theme import CLINTRACE_CSS, LOGO_MARK_PATH, load_logo_svg

    assert LOGO_MARK_PATH.exists()
    for variant in ("mark", "light", "dark"):
        svg = load_logo_svg(variant)
        assert "<svg" in svg and "</svg>" in svg
        svg_without_xmlns = svg.replace('xmlns="http://www.w3.org/2000/svg"', "")
        assert "http://" not in svg_without_xmlns and "https://" not in svg_without_xmlns
        assert "<image" not in svg.lower()
        assert "viewBox=" in svg
        # Parse cleanly as valid XML
        root = ET.fromstring(svg)
        assert root.tag.endswith("svg")
        if variant in ("light", "dark"):
            assert "Cohort" in svg and "Proof" in svg

    assert "@keyframes ctFadeIn" in CLINTRACE_CSS
    assert "@keyframes ctRiseIn" in CLINTRACE_CSS
    assert "translateY(-2.5px)" in CLINTRACE_CSS
    assert "@media (prefers-reduced-motion: reduce)" in CLINTRACE_CSS
    assert "ct-card-kpi" in kpi_card_html("Metric", "42", "Sub", "teal")


def test_overflow_prevention_header_clearance_and_chart_polish() -> None:
    from dashboard.theme import CLINTRACE_CSS

    # Proof card must use container-responsive wrapping without clipping overflow.
    assert "container-type: inline-size;" in CLINTRACE_CSS
    assert "minmax(0, 1fr)" in CLINTRACE_CSS
    proof_block = CLINTRACE_CSS.split(".ct-proof-card {", 1)[1].split("}", 1)[0]
    assert "overflow: hidden" not in proof_block

    # Badges must wrap naturally inside narrow columns.
    badge_block = CLINTRACE_CSS.split(".ct-badge {", 1)[1].split("}", 1)[0]
    assert "white-space: normal" in badge_block
    assert "overflow-wrap: anywhere" in badge_block

    # Fixed Streamlit header must have clearance & opaque background so Deploy never overlaps cards.
    assert "padding-top: 3.85rem !important;" in CLINTRACE_CSS
    assert "header[data-testid=\"stHeader\"]" in CLINTRACE_CSS
    assert "border-bottom: 1px solid var(--ct-border);" in CLINTRACE_CSS

    # Responsive breakpoint rules for tablet / smaller laptop widths.
    assert "@media (max-width: 1080px)" in CLINTRACE_CSS
    assert "@media (max-width: 768px)" in CLINTRACE_CSS

    # Charts use consistent rounded bars & subtle dotted gridlines without altering data.
    vol = build_ingestion_volume_chart([
        {"table_name": "patients", "rows_accepted": 100, "rows_rejected": 5}
    ])
    assert vol is not None
    assert vol.data[0].marker.cornerradius == 4
    assert vol.layout.xaxis.griddash == "dot"
    assert vol.layout.paper_bgcolor == "#FFFFFF"

    agg = build_aggregate_bar_chart(
        [{"diagnosis_description": "Diabetes", "diagnosis_code": "44054006", "distinct_patient_count": 50}],
        label_key="diagnosis_description",
        secondary_key="diagnosis_code",
        title="Test Diagnoses",
    )
    assert agg is not None
    assert agg.data[0].marker.cornerradius == 4
    assert agg.layout.xaxis.griddash == "dot"
