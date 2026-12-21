from __future__ import annotations

import json
import pathlib
import threading
import time
import urllib.error
from dataclasses import dataclass

import pytest
from starlette.testclient import TestClient

from src import sec_edgar_snapshot
from src.contractor_dossier import ContractorDossier, fetch_contractor_dossiers
from src.server import create_app


@dataclass(frozen=True)
class FakeChargeResult:
    event_charge_limit_reached: bool
    charged_count: int
    chargeable_within_limit: dict[str, int | None]


def _sec_tickers_payload():
    return {
        "0": {"cik_str": 936468, "ticker": "LMT", "title": "LOCKHEED MARTIN CORP"},
        "1": {"cik_str": 1321655, "ticker": "PLTR", "title": "Palantir Technologies Inc."},
    }


def _sec_submissions_payload(ticker: str, name: str):
    return {
        "name": name,
        "tickers": [ticker],
        "filings": {
            "recent": {
                "form": ["10-K", "8-K"],
                "filingDate": ["2026-02-01", "2026-03-01"],
                "accessionNumber": ["0000936468-26-000010", "0000936468-26-000011"],
                "primaryDocument": ["lmt-10k.htm", "lmt-8k.htm"],
            }
        },
    }


def _sec_concept_payload(latest_val: float, prior_val: float):
    return {
        "units": {
            "USD": [
                {
                    "start": "2024-01-01",
                    "end": "2024-12-31",
                    "val": prior_val,
                    "form": "10-K",
                    "filed": "2025-02-01",
                    "fy": 2024,
                    "accn": "0001",
                },
                {
                    "start": "2025-01-01",
                    "end": "2025-12-31",
                    "val": latest_val,
                    "form": "10-K",
                    "filed": "2026-02-01",
                    "fy": 2025,
                    "accn": "0002",
                },
            ]
        }
    }


def _make_sec_stub(revenue_latest=70_000_000_000.0):
    def fake_sec_get(url: str, headers: dict):
        if "company_tickers.json" in url:
            return _sec_tickers_payload()
        if "CIK0000936468.json" in url:
            return _sec_submissions_payload("LMT", "LOCKHEED MARTIN CORP")
        if "CIK0001321655.json" in url:
            return _sec_submissions_payload("PLTR", "Palantir Technologies Inc.")
        if "RevenueFromContractWithCustomerExcludingAssessedTax" in url:
            return _sec_concept_payload(revenue_latest, 65_000_000_000.0)
        if "NetCashProvidedByUsedInOperatingActivities" in url:
            return _sec_concept_payload(8_000_000_000.0, 7_500_000_000.0)
        if "PaymentsToAcquirePropertyPlantAndEquipment" in url:
            return _sec_concept_payload(1_500_000_000.0, 1_400_000_000.0)
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    return fake_sec_get


def test_usaspending_payload_includes_sort_field():
    posts = []

    def fake_post(url: str, payload: dict, headers: dict | None = None):
        posts.append((url, payload))
        if "spending_by_award" in url:
            return {
                "results": [
                    {
                        "Award ID": "FA8611-26-C-0001",
                        "Recipient Name": "LOCKHEED MARTIN CORP",
                        "Start Date": "2026-01-01",
                        "End Date": "2027-01-01",
                        "Award Amount": 1_000_000_000.0,
                        "Awarding Agency": "Department of Defense",
                        "Awarding Sub Agency": "Department of the Air Force",
                        "Award Type": "Definitive Contract",
                        "Description": "F-35 sustainment",
                        "generated_internal_id": "CONT_AWD_1",
                    }
                ]
            }
        if "awarding_agency" in url:
            return {"results": [{"name": "Department of Defense", "code": "DOD", "amount": 1_000_000_000.0}]}
        if "naics" in url:
            return {"results": [{"code": "336411", "name": "Aircraft Manufacturing", "amount": 1_000_000_000.0}]}
        return {"results": []}

    def fake_get(url: str, headers: dict | None = None):
        if "api.usaspending.gov/api/v2/awards/" in url:
            return {"recipient": {"recipient_uei": "FYHNA5WC8XD7", "recipient_name": "LOCKHEED MARTIN CORP"}}
        return _make_sec_stub()(url, headers or {})

    fetch_contractor_dossiers(
        ["Lockheed Martin"],
        http_post=fake_post,
        http_get=fake_get,
        sec_http_get=_make_sec_stub(),
        user_agent="GovDossierTest/1.0 (ops@example.com)",
    )

    award_posts = [p for url, p in posts if "spending_by_award" in url]
    assert len(award_posts) == 1
    body = award_posts[0]
    assert body["sort"] == "Award Amount"
    assert body["order"] == "desc"
    assert body["sort"] in body["fields"]
    assert body["filters"]["award_type_codes"] == ["A", "B", "C", "D"]


def test_dossier_joins_usaspending_and_sec_concentration_pct():
    def fake_post(url: str, payload: dict, headers: dict | None = None):
        if "spending_by_award" in url:
            return {
                "results": [
                    {
                        "Award ID": "A1",
                        "Recipient Name": "LOCKHEED MARTIN CORP",
                        "Start Date": "2026-01-01",
                        "End Date": "2026-12-31",
                        "Award Amount": 35_000_000_000.0,
                        "Awarding Agency": "Department of Defense",
                        "Awarding Sub Agency": "Air Force",
                        "Award Type": "C",
                        "Description": None,
                        "generated_internal_id": "CONT_AWD_1",
                    }
                ]
            }
        if "awarding_agency" in url:
            return {"results": [{"name": "Department of Defense", "code": "DOD", "amount": 35_000_000_000.0}]}
        if "naics" in url:
            return {"results": [{"code": "336411", "name": "Aircraft Manufacturing", "amount": 35_000_000_000.0}]}
        return {"results": []}

    def fake_get(url: str, headers: dict | None = None):
        if "api.usaspending.gov/api/v2/awards/" in url:
            return {
                "description": "Hydrated contract description",
                "recipient": {"recipient_uei": "FYHNA5WC8XD7", "recipient_name": "LOCKHEED MARTIN CORP"},
            }
        return _make_sec_stub(70_000_000_000.0)(url, headers or {})

    items = fetch_contractor_dossiers(
        ["LMT"],
        http_post=fake_post,
        http_get=fake_get,
        sec_http_get=_make_sec_stub(70_000_000_000.0),
        user_agent="GovDossierTest/1.0 (ops@example.com)",
    )
    assert len(items) == 1
    d = items[0]
    assert d["status"] == "ok"
    assert d["billable"] is True
    assert d["uei"] == "FYHNA5WC8XD7"
    assert d["sec_cik"] == "0000936468"
    assert d["sec_ticker"] == "LMT"
    assert d["total_contract_obligations_usd"] == 35_000_000_000.0
    assert d["sec_annual_revenue_usd"] == 70_000_000_000.0
    assert d["federal_awards_to_revenue_pct"] == 50.0
    assert d["top_awards"][0]["description"] == "Hydrated contract description"

    # Zero / None revenue safety
    items_zero = fetch_contractor_dossiers(
        ["LMT"],
        http_post=fake_post,
        http_get=fake_get,
        sec_http_get=_make_sec_stub(0.0),
        user_agent="GovDossierTest/1.0 (ops@example.com)",
    )
    assert items_zero[0]["federal_awards_to_revenue_pct"] is None


def test_sam_byok_skipped_cleanly_without_key():
    get_urls = []

    def fake_post(url: str, payload: dict, headers: dict | None = None):
        if "spending_by_award" in url:
            return {"results": [{"Award ID": "P1", "Recipient Name": "Palantir Technologies Inc.", "Award Amount": 100.0, "generated_internal_id": "CONT_P1"}]}
        if "awarding_agency" in url:
            return {"results": [{"name": "DOD", "code": "DOD", "amount": 500_000_000.0}]}
        if "naics" in url:
            return {"results": [{"code": "541511", "name": "Custom Computer Programming", "amount": 500_000_000.0}]}
        return {"results": []}

    def fake_get(url: str, headers: dict | None = None):
        get_urls.append(url)
        if "api.usaspending.gov/api/v2/awards/" in url:
            return {"recipient": {"recipient_uei": "PALANTIRUEI1", "recipient_name": "Palantir Technologies Inc."}}
        raise AssertionError(f"Unexpected GET URL: {url}")

    items = fetch_contractor_dossiers(
        ["Palantir"],
        sam_api_key=None,
        http_post=fake_post,
        http_get=fake_get,
        sec_http_get=_make_sec_stub(3_000_000_000.0),
        user_agent="GovDossierTest/1.0 (ops@example.com)",
    )
    assert not any("api.sam.gov" in u for u in get_urls)
    assert items[0]["sam_status"] == "skipped_no_api_key"
    assert items[0]["open_solicitations"] == []


def test_sam_rate_limit_graceful_degradation():
    def fake_post(url: str, payload: dict, headers: dict | None = None):
        if "spending_by_award" in url:
            return {"results": [{"Award ID": "P1", "Recipient Name": "Palantir Technologies Inc.", "Award Amount": 100.0, "generated_internal_id": "CONT_P1"}]}
        if "awarding_agency" in url:
            return {"results": [{"name": "DOD", "code": "DOD", "amount": 500_000_000.0}]}
        if "naics" in url:
            return {"results": [{"code": "541511", "name": "Custom Computer Programming", "amount": 500_000_000.0}]}
        return {"results": []}

    def fake_get(url: str, headers: dict | None = None):
        if "api.usaspending.gov/api/v2/awards/" in url:
            return {"recipient": {"recipient_uei": "PALANTIRUEI1", "recipient_name": "Palantir Technologies Inc."}}
        if "api.sam.gov" in url:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
        raise AssertionError(f"Unexpected URL: {url}")

    items = fetch_contractor_dossiers(
        ["Palantir"],
        sam_api_key="dummy-sam-secret-key",
        http_post=fake_post,
        http_get=fake_get,
        sec_http_get=_make_sec_stub(2_500_000_000.0),
        user_agent="GovDossierTest/1.0 (ops@example.com)",
    )
    assert len(items) == 1
    d = items[0]
    assert d["status"] == "partial"
    assert d["billable"] is True
    assert d["sam_status"] == "rate_limited"
    assert d["open_solicitations"] == []
    assert d["total_contract_obligations_usd"] == 500_000_000.0
    assert d["sec_ticker"] == "PLTR"
    assert d["federal_awards_to_revenue_pct"] == 20.0


def test_mcp_input_bounds_and_zero_charge_on_error(monkeypatch):
    monkeypatch.delenv("X402_PAY_TO", raising=False)
    monkeypatch.delenv("APIFY_IS_AT_HOME", raising=False)
    charges = []

    async def fake_charge(**kwargs):
        charges.append(kwargs)
        return FakeChargeResult(False, kwargs.get("count", 1), {"contractor-dossier": 99})

    monkeypatch.setattr("src.server.Actor.charge", fake_charge)

    app = create_app()
    with TestClient(app) as client:
        # Malformed JSON on /mcp
        r_bad = client.post("/mcp", content=b"{not-json", headers={"Content-Type": "application/json", "X-Actor-Request-ID": "r1"})
        assert r_bad.status_code == 400

        # Empty companies on /mcp tools/call
        r_empty = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_contractor_dossiers", "arguments": {"companies": []}}},
            headers={"Accept": "application/json, text/event-stream", "X-Actor-Request-ID": "r2"},
        )
        assert r_empty.status_code == 400

        # >20 companies on /mcp tools/call
        r_many = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_contractor_dossiers", "arguments": {"companies": [f"C{i}" for i in range(21)]}}},
            headers={"Accept": "application/json, text/event-stream", "X-Actor-Request-ID": "r3"},
        )
        assert r_many.status_code == 400

        # Malformed JSON on /v1/dossiers
        r_rest_bad = client.post("/v1/dossiers", content=b"{bad", headers={"Content-Type": "application/json"})
        assert r_rest_bad.status_code == 400

    assert charges == []


def test_global_sec_rate_lock_preserved(monkeypatch):
    monkeypatch.setattr(sec_edgar_snapshot, "_TICKERS_CACHE", None)
    monkeypatch.setattr(sec_edgar_snapshot, "_LAST_SEC_REQUEST_TS", 0.0)
    sec_calls = []
    sec_call_times = []
    lock = threading.Lock()

    def fake_default_http_get(url: str, headers: dict, timeout: float = 15.0):
        with lock:
            sec_calls.append(url)
            sec_call_times.append(time.monotonic())
        return _make_sec_stub()(url, headers)

    monkeypatch.setattr(sec_edgar_snapshot, "default_http_get", fake_default_http_get)

    def fake_post(url: str, payload: dict, headers: dict | None = None):
        if "spending_by_award" in url:
            return {"results": [{"Award ID": "A1", "Recipient Name": "LOCKHEED MARTIN CORP", "Award Amount": 100.0, "generated_internal_id": "CONT_1"}]}
        if "awarding_agency" in url:
            return {"results": [{"name": "DOD", "code": "DOD", "amount": 100.0}]}
        if "naics" in url:
            return {"results": [{"code": "336411", "name": "Aircraft Manufacturing", "amount": 100.0}]}
        return {"results": []}

    def fake_get(url: str, headers: dict | None = None):
        return {"recipient": {"recipient_uei": "FYHNA5WC8XD7", "recipient_name": "LOCKHEED MARTIN CORP"}}

    def worker():
        fetch_contractor_dossiers(
            ["LMT"],
            http_post=fake_post,
            http_get=fake_get,
            sec_http_get=None,
            user_agent="GovDossierTest/1.0 (ops@example.com)",
        )

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ticker_downloads = [u for u in sec_calls if "company_tickers.json" in u]
    assert len(ticker_downloads) == 1
    deltas = [sec_call_times[i] - sec_call_times[i - 1] for i in range(1, len(sec_call_times))]
    assert all(d >= 0.10 for d in deltas), f"SEC rate spacing too tight: {deltas}"


def test_output_and_dataset_schema_alignment():
    root = pathlib.Path(__file__).resolve().parent.parent
    actor_cfg = json.loads((root / ".actor" / "actor.json").read_text())
    output_cfg = json.loads((root / ".actor" / "output_schema.json").read_text())
    dataset_cfg = json.loads((root / ".actor" / "dataset_schema.json").read_text())

    assert actor_cfg["output"] == "./output_schema.json"
    assert actor_cfg["storages"]["dataset"] == "./dataset_schema.json"
    assert output_cfg["actorOutputSchemaVersion"] == 1
    assert "{{links.apiDefaultDatasetUrl}}/items" in output_cfg["properties"]["results"]["template"]

    model_fields = set(ContractorDossier.model_fields.keys())
    dataset_fields = set(dataset_cfg["fields"]["properties"].keys())
    assert model_fields == dataset_fields


def test_mcp_streamable_http_billing_and_x402_spoof_protection(monkeypatch):
    monkeypatch.setenv("X402_PAY_TO", "0x1111111111111111111111111111111111111111")
    monkeypatch.setenv("APIFY_IS_AT_HOME", "1")
    charges = []

    async def fake_charge(event_name: str, *, count: int = 1, idempotency_key: str | None = None, request_id: str | None = None):
        charges.append({"event_name": event_name, "count": count, "idempotency_key": idempotency_key, "request_id": request_id})
        return FakeChargeResult(False, count, {"contractor-dossier": 99})

    def fake_dossiers(companies, **kwargs):
        return [
            {
                "query": companies[0],
                "status": "ok",
                "billable": True,
                "recipient_name": "LOCKHEED MARTIN CORP",
                "uei": "FYHNA5WC8XD7",
                "lookback_days": 365,
                "total_contract_obligations_usd": 1000.0,
                "award_count_returned": 1,
                "top_agencies": [],
                "top_naics": [],
                "top_awards": [],
                "grant_obligations_usd": None,
                "sec_cik": "0000936468",
                "sec_ticker": "LMT",
                "sec_annual_revenue_usd": 70000.0,
                "sec_revenue_period_end": "2025-12-31",
                "sec_revenue_yoy_pct": 5.0,
                "sec_annual_fcf_usd": 6500.0,
                "federal_awards_to_revenue_pct": 1.43,
                "open_solicitations": [],
                "sam_status": "skipped_no_api_key",
                "sources_queried": ["usaspending", "sec_edgar"],
            }
        ]

    monkeypatch.setattr("src.server.Actor.charge", fake_charge)
    monkeypatch.setattr("src.server.fetch_contractor_dossiers", fake_dossiers)

    app = create_app()
    with TestClient(app) as client:
        r_list = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert r_list.status_code == 200
        assert "get_contractor_dossiers" in r_list.text

        r_call = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_contractor_dossiers", "arguments": {"companies": ["LMT"]}},
            },
            headers={"Accept": "application/json, text/event-stream", "X-Actor-Request-ID": "req-mcp-1"},
        )
        assert r_call.status_code == 200
        assert len(charges) == 1
        assert charges[0]["event_name"] == "contractor-dossier"
        assert charges[0]["request_id"] == "req-mcp-1"

        # Outside Apify with X402_PAY_TO set, spoofed X-Actor-Request-ID must still get 402
        monkeypatch.delenv("APIFY_IS_AT_HOME", raising=False)
        r_402 = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_contractor_dossiers", "arguments": {"companies": ["LMT"]}},
            },
            headers={"Accept": "application/json, text/event-stream", "X-Actor-Request-ID": "spoofed-id"},
        )
        assert r_402.status_code == 402
        assert "PAYMENT-REQUIRED" in r_402.headers


def test_include_grants_queries_grant_codes():
    grant_posts = []

    def fake_post(url: str, payload: dict, headers: dict | None = None):
        grant_posts.append((url, payload))
        if payload.get("filters", {}).get("award_type_codes") == ["02", "03", "04", "05"]:
            return {"results": [{"name": "NSF", "code": "NSF", "amount": 2_500_000.0}]}
        if "spending_by_award" in url:
            return {"results": [{"Award ID": "A1", "Recipient Name": "LOCKHEED MARTIN CORP", "Award Amount": 100.0, "generated_internal_id": "CONT_1"}]}
        if "awarding_agency" in url:
            return {"results": [{"name": "DOD", "code": "DOD", "amount": 1000.0}]}
        if "naics" in url:
            return {"results": [{"code": "336411", "name": "Aircraft Manufacturing", "amount": 1000.0}]}
        return {"results": []}

    def fake_get(url: str, headers: dict | None = None):
        return {"recipient": {"recipient_uei": "FYHNA5WC8XD7", "recipient_name": "LOCKHEED MARTIN CORP"}}

    items = fetch_contractor_dossiers(
        ["LMT"],
        include_grants=True,
        http_post=fake_post,
        http_get=fake_get,
        sec_http_get=_make_sec_stub(),
        user_agent="GovDossierTest/1.0 (ops@example.com)",
    )
    assert items[0]["grant_obligations_usd"] == 2_500_000.0
    assert any(p.get("filters", {}).get("award_type_codes") == ["02", "03", "04", "05"] for _, p in grant_posts)
