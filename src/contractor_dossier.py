"""Pure-HTTP Federal Contractor Diligence Dossier joiner (USAspending + SEC EDGAR + optional SAM.gov)."""

from __future__ import annotations

import datetime
import gzip
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from src import sec_edgar_snapshot

_USASPENDING_BASE = "https://api.usaspending.gov"
_SAM_OPPORTUNITIES_URL = "https://api.sam.gov/opportunities/v2/search"
_CONTRACT_CODES = ["A", "B", "C", "D"]
_GRANT_CODES = ["02", "03", "04", "05"]
_AWARD_FIELDS = [
    "Award ID",
    "Recipient Name",
    "Start Date",
    "End Date",
    "Award Amount",
    "Awarding Agency",
    "Awarding Sub Agency",
    "Award Type",
    "Description",
    "generated_internal_id",
]
_MIN_USASPENDING_DATE = datetime.date(2008, 1, 1)
_CORP_SUFFIXES = {
    "inc",
    "incorporated",
    "corp",
    "corporation",
    "co",
    "company",
    "llc",
    "ltd",
    "limited",
    "plc",
    "lp",
    "llp",
    "nv",
    "sa",
    "ag",
    "holdings",
    "holding",
    "group",
}


class ContractorDossier(BaseModel):
    query: str
    status: Literal["ok", "partial", "not_found", "error"]
    billable: bool
    recipient_name: str | None = None
    uei: str | None = None
    lookback_days: int
    total_contract_obligations_usd: float = 0.0
    award_count_returned: int = 0
    top_agencies: list[dict[str, Any]] = Field(default_factory=list)
    top_naics: list[dict[str, Any]] = Field(default_factory=list)
    top_awards: list[dict[str, Any]] = Field(default_factory=list)
    grant_obligations_usd: float | None = None
    sec_cik: str | None = None
    sec_ticker: str | None = None
    sec_annual_revenue_usd: float | None = None
    sec_revenue_period_end: str | None = None
    sec_revenue_yoy_pct: float | None = None
    sec_annual_fcf_usd: float | None = None
    federal_awards_to_revenue_pct: float | None = None
    open_solicitations: list[dict[str, Any]] = Field(default_factory=list)
    sam_status: Literal["ok", "skipped_no_api_key", "rate_limited", "error"]
    sources_queried: list[str] = Field(default_factory=list)


def default_http_get(
    url: str, headers: dict[str, str] | None = None, timeout: float = 20.0
) -> dict[str, Any]:
    req_headers = dict(headers or {})
    req_headers.setdefault("Accept", "application/json")
    req_headers.setdefault("Accept-Encoding", "gzip")
    request = urllib.request.Request(url, headers=req_headers, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        encoding = response.headers.get("Content-Encoding", "")
        if "gzip" in encoding.lower():
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def default_http_post(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout: float = 25.0,
) -> dict[str, Any]:
    req_headers = dict(headers or {})
    req_headers.setdefault("Content-Type", "application/json")
    req_headers.setdefault("Accept", "application/json")
    req_headers.setdefault("Accept-Encoding", "gzip")
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        encoding = response.headers.get("Content-Encoding", "")
        if "gzip" in encoding.lower():
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def _is_uei(raw: str) -> bool:
    text = raw.strip().upper()
    return len(text) == 12 and text.isalnum() and any("0" <= c <= "9" for c in text)


def _strip_jurisdiction(name: str) -> str:
    return re.sub(r"\s*/[A-Z]{2,3}/?$", "", name.strip()).strip()


def _tokenize_name(name: str) -> list[str]:
    cleaned = _strip_jurisdiction(name).lower()
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    return [tok for tok in cleaned.split() if tok]


def _stem_tokens(tokens: list[str]) -> list[str]:
    out = list(tokens)
    while out and out[-1] in _CORP_SUFFIXES:
        out.pop()
    return out or tokens


def _get_sec_tickers_map(
    user_agent: str,
    sec_http_get: Callable[..., dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    headers = {
        "User-Agent": user_agent,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    if sec_http_get is None:
        with sec_edgar_snapshot._TICKERS_CACHE_LOCK:
            now = time.monotonic()
            cached = sec_edgar_snapshot._TICKERS_CACHE
            if cached is not None and (now - cached[0]) < sec_edgar_snapshot._TICKERS_TTL_SEC:
                return cached[1]
            sec_edgar_snapshot._acquire_global_sec_slot(0.12)
            payload = sec_edgar_snapshot.default_http_get(
                sec_edgar_snapshot._TICKERS_URL, headers
            )
            parsed = sec_edgar_snapshot._ticker_map(payload)
            sec_edgar_snapshot._TICKERS_CACHE = (time.monotonic(), parsed)
            return parsed
    payload = sec_http_get(sec_edgar_snapshot._TICKERS_URL, headers)
    return sec_edgar_snapshot._ticker_map(payload)


def _match_sec_entry(
    query: str, tickers_map: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    q = query.strip()
    if not q:
        return None
    upper = q.upper()
    if upper in tickers_map:
        return tickers_map[upper]

    q_tokens = _stem_tokens(_tokenize_name(q))
    if not q_tokens:
        return None

    # 1. Exact stem match
    for entry in tickers_map.values():
        title = entry.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        if _stem_tokens(_tokenize_name(title)) == q_tokens:
            return entry

    # 2. Clean prefix token match (pick shortest matching title)
    prefix_matches: list[tuple[int, dict[str, Any]]] = []
    for entry in tickers_map.values():
        title = entry.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        t_tokens = _tokenize_name(title)
        if len(t_tokens) >= len(q_tokens) and t_tokens[: len(q_tokens)] == q_tokens:
            prefix_matches.append((len(t_tokens), entry))
    if prefix_matches:
        prefix_matches.sort(key=lambda pair: pair[0])
        return prefix_matches[0][1]
    return None


def _http_status(exc: BaseException) -> int | None:
    for attr in ("code", "status_code", "status"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    resp = getattr(exc, "response", None)
    if resp is not None and isinstance(getattr(resp, "status_code", None), int):
        return resp.status_code
    return None


def _to_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _fetch_single_dossier(
    query: str,
    *,
    lookback_days: int,
    max_awards: int,
    include_grants: bool,
    sam_api_key: str | None,
    post_fn: Callable[..., dict[str, Any]],
    get_fn: Callable[..., dict[str, Any]],
    sec_http_get: Callable[..., dict[str, Any]] | None,
    user_agent: str,
    end_date: datetime.date,
) -> dict[str, Any]:
    start_date = max(
        _MIN_USASPENDING_DATE,
        end_date - datetime.timedelta(days=lookback_days),
    )
    usaspending_headers = {
        "User-Agent": user_agent,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    sources_queried: list[str] = ["usaspending"]

    # Resolve SEC ticker/name hint up front if query is a ticker or company name
    sec_entry: dict[str, Any] | None = None
    sec_tickers_failed = False
    tickers_map: dict[str, dict[str, Any]] = {}
    try:
        tickers_map = _get_sec_tickers_map(user_agent, sec_http_get)
    except Exception:
        sec_tickers_failed = True

    q_clean = query.strip()
    is_uei_query = _is_uei(q_clean)
    if not is_uei_query and tickers_map:
        if q_clean.upper() in tickers_map:
            sec_entry = tickers_map[q_clean.upper()]
        else:
            sec_entry = _match_sec_entry(q_clean, tickers_map)

    usaspending_filters: dict[str, Any] = {
        "time_period": [
            {
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
            }
        ],
        "award_type_codes": list(_CONTRACT_CODES),
    }
    if is_uei_query:
        usaspending_filters["recipient_ueis"] = [q_clean.upper()]
    else:
        search_name = (
            _strip_jurisdiction(sec_entry["title"])
            if sec_entry and isinstance(sec_entry.get("title"), str) and q_clean.upper() in tickers_map
            else q_clean
        )
        usaspending_filters["recipient_search_text"] = [search_name]

    usaspending_failed = False
    raw_awards: list[dict[str, Any]] = []
    raw_agencies: list[dict[str, Any]] = []
    raw_naics: list[dict[str, Any]] = []

    try:
        award_resp = post_fn(
            f"{_USASPENDING_BASE}/api/v2/search/spending_by_award/",
            {
                "fields": list(_AWARD_FIELDS),
                "filters": usaspending_filters,
                "limit": max_awards,
                "page": 1,
                "sort": "Award Amount",
                "order": "desc",
            },
            usaspending_headers,
        )
        if isinstance(award_resp, dict) and isinstance(award_resp.get("results"), list):
            raw_awards = [r for r in award_resp["results"] if isinstance(r, dict)]
    except Exception:
        usaspending_failed = True

    try:
        ag_resp = post_fn(
            f"{_USASPENDING_BASE}/api/v2/search/spending_by_category/awarding_agency/",
            {
                "filters": usaspending_filters,
                "limit": 5,
                "page": 1,
            },
            usaspending_headers,
        )
        if isinstance(ag_resp, dict) and isinstance(ag_resp.get("results"), list):
            raw_agencies = [r for r in ag_resp["results"] if isinstance(r, dict)]
    except Exception:
        usaspending_failed = True

    try:
        naics_resp = post_fn(
            f"{_USASPENDING_BASE}/api/v2/search/spending_by_category/naics/",
            {
                "filters": usaspending_filters,
                "limit": 5,
                "page": 1,
            },
            usaspending_headers,
        )
        if isinstance(naics_resp, dict) and isinstance(naics_resp.get("results"), list):
            raw_naics = [r for r in naics_resp["results"] if isinstance(r, dict)]
    except Exception:
        usaspending_failed = True

    recipient_name: str | None = None
    uei: str | None = q_clean.upper() if is_uei_query else None
    top_awards: list[dict[str, Any]] = []

    for idx, row in enumerate(raw_awards[:max_awards]):
        r_name = row.get("Recipient Name")
        if recipient_name is None and isinstance(r_name, str) and r_name.strip():
            recipient_name = r_name.strip()

        desc = row.get("Description")
        gen_id = row.get("generated_internal_id")
        if idx < 3 and isinstance(gen_id, str) and gen_id.strip():
            try:
                hydrated = get_fn(
                    f"{_USASPENDING_BASE}/api/v2/awards/{urllib.parse.quote(gen_id.strip())}/",
                    {"User-Agent": user_agent, "Accept": "application/json"},
                )
                if isinstance(hydrated, dict):
                    rec = hydrated.get("recipient")
                    if isinstance(rec, dict):
                        rec_uei = rec.get("recipient_uei")
                        if uei is None and isinstance(rec_uei, str) and rec_uei.strip():
                            uei = rec_uei.strip().upper()
                        rec_nm = rec.get("recipient_name")
                        if recipient_name is None and isinstance(rec_nm, str) and rec_nm.strip():
                            recipient_name = rec_nm.strip()
                    if not desc and isinstance(hydrated.get("description"), str):
                        desc = hydrated.get("description")
            except Exception:
                pass

        top_awards.append(
            {
                "award_id": row.get("Award ID"),
                "awarding_agency": row.get("Awarding Agency"),
                "sub_agency": row.get("Awarding Sub Agency"),
                "award_amount_usd": _to_float(row.get("Award Amount")),
                "start_date": row.get("Start Date"),
                "end_date": row.get("End Date"),
                "award_type": row.get("Award Type"),
                "description": desc,
                "generated_internal_id": gen_id,
            }
        )

    top_agencies = [
        {
            "name": row.get("name"),
            "code": row.get("code"),
            "amount_usd": round(_to_float(row.get("amount")) or 0.0, 2),
        }
        for row in raw_agencies[:5]
    ]
    top_naics = [
        {
            "code": row.get("code"),
            "description": row.get("name"),
            "amount_usd": round(_to_float(row.get("amount")) or 0.0, 2),
        }
        for row in raw_naics[:5]
    ]

    if top_agencies:
        total_contract_obligations_usd = round(
            sum(item["amount_usd"] for item in top_agencies), 2
        )
    else:
        total_contract_obligations_usd = round(
            sum((item.get("award_amount_usd") or 0.0) for item in top_awards), 2
        )

    grant_obligations_usd: float | None = None
    if include_grants:
        grant_filters = dict(usaspending_filters)
        grant_filters["award_type_codes"] = list(_GRANT_CODES)
        try:
            g_resp = post_fn(
                f"{_USASPENDING_BASE}/api/v2/search/spending_by_category/awarding_agency/",
                {"filters": grant_filters, "limit": 10, "page": 1},
                usaspending_headers,
            )
            g_rows = g_resp.get("results", []) if isinstance(g_resp, dict) else []
            grant_obligations_usd = round(
                sum((_to_float(r.get("amount")) or 0.0) for r in g_rows if isinstance(r, dict)),
                2,
            )
        except Exception:
            usaspending_failed = True
            grant_obligations_usd = 0.0

    # Match SEC entry via recipient_name if not resolved yet (e.g., UEI query)
    if sec_entry is None and recipient_name and tickers_map:
        sec_entry = _match_sec_entry(recipient_name, tickers_map)

    sec_cik: str | None = None
    sec_ticker: str | None = None
    sec_annual_revenue_usd: float | None = None
    sec_revenue_period_end: str | None = None
    sec_revenue_yoy_pct: float | None = None
    sec_annual_fcf_usd: float | None = None
    sec_failed = sec_tickers_failed

    if sec_entry is not None:
        sources_queried.append("sec_edgar")
        try:
            cik_hint = sec_edgar_snapshot.normalize_cik(sec_entry["cik_str"])
            snaps = sec_edgar_snapshot.fetch_company_snapshots(
                [cik_hint],
                http_get=sec_http_get,
                user_agent=user_agent,
                max_filings=5,
            )
            if snaps and snaps[0].get("status") == "OK":
                snap = snaps[0]
                sec_cik = snap.get("cik")
                sec_ticker = snap.get("ticker")
                sec_annual_revenue_usd = _to_float(snap.get("annual_revenue_usd"))
                sec_revenue_period_end = snap.get("revenue_period_end")
                sec_revenue_yoy_pct = _to_float(snap.get("revenue_yoy_pct"))
                sec_annual_fcf_usd = _to_float(snap.get("annual_fcf_usd"))
                if recipient_name is None and isinstance(snap.get("company_name"), str):
                    recipient_name = snap["company_name"]
            elif snaps and snaps[0].get("status") == "UPSTREAM_ERROR":
                sec_failed = True
        except Exception:
            sec_failed = True

    federal_awards_to_revenue_pct: float | None = None
    if (
        total_contract_obligations_usd > 0
        and sec_annual_revenue_usd is not None
        and sec_annual_revenue_usd > 0
    ):
        federal_awards_to_revenue_pct = round(
            (total_contract_obligations_usd / sec_annual_revenue_usd) * 100.0, 2
        )

    open_solicitations: list[dict[str, Any]] = []
    sam_status: Literal["ok", "skipped_no_api_key", "rate_limited", "error"]
    if not sam_api_key or not str(sam_api_key).strip():
        sam_status = "skipped_no_api_key"
    else:
        sources_queried.append("sam_gov")
        sam_params: dict[str, str] = {
            "api_key": str(sam_api_key).strip(),
            "postedFrom": start_date.strftime("%m/%d/%Y"),
            "postedTo": end_date.strftime("%m/%d/%Y"),
            "limit": "10",
        }
        if top_naics and top_naics[0].get("code"):
            sam_params["ncode"] = str(top_naics[0]["code"])
        sam_url = f"{_SAM_OPPORTUNITIES_URL}?{urllib.parse.urlencode(sam_params)}"
        try:
            sam_payload = get_fn(
                sam_url,
                {"User-Agent": user_agent, "Accept": "application/json"},
            )
            opps = (
                sam_payload.get("opportunitiesData", [])
                if isinstance(sam_payload, dict)
                else []
            )
            for opp in opps[:10]:
                if not isinstance(opp, dict):
                    continue
                open_solicitations.append(
                    {
                        "notice_id": opp.get("noticeId"),
                        "title": opp.get("title"),
                        "solicitation_number": opp.get("solicitationNumber"),
                        "posted_date": opp.get("postedDate"),
                        "response_deadline": opp.get("responseDeadLine"),
                        "naics_code": opp.get("naicsCode"),
                        "ui_link": opp.get("uiLink"),
                    }
                )
            sam_status = "ok"
        except Exception as exc:
            if _http_status(exc) == 429:
                sam_status = "rate_limited"
            else:
                sam_status = "error"

    has_usaspending = bool(
        top_awards or top_agencies or total_contract_obligations_usd > 0 or (grant_obligations_usd or 0) > 0
    )
    has_sec = sec_cik is not None

    status: Literal["ok", "partial", "not_found", "error"]
    billable: bool
    if not has_usaspending and not has_sec:
        status = "error" if usaspending_failed else "not_found"
        billable = False
    else:
        degraded = (
            usaspending_failed
            or sec_failed
            or sam_status in ("rate_limited", "error")
            or (has_sec and not has_usaspending)
        )
        status = "partial" if degraded else "ok"
        billable = True

    dossier = ContractorDossier(
        query=query,
        status=status,
        billable=billable,
        recipient_name=recipient_name,
        uei=uei,
        lookback_days=lookback_days,
        total_contract_obligations_usd=total_contract_obligations_usd,
        award_count_returned=len(top_awards),
        top_agencies=top_agencies,
        top_naics=top_naics,
        top_awards=top_awards,
        grant_obligations_usd=grant_obligations_usd,
        sec_cik=sec_cik,
        sec_ticker=sec_ticker,
        sec_annual_revenue_usd=sec_annual_revenue_usd,
        sec_revenue_period_end=sec_revenue_period_end,
        sec_revenue_yoy_pct=sec_revenue_yoy_pct,
        sec_annual_fcf_usd=sec_annual_fcf_usd,
        federal_awards_to_revenue_pct=federal_awards_to_revenue_pct,
        open_solicitations=open_solicitations,
        sam_status=sam_status,
        sources_queried=sources_queried,
    )
    return dossier.model_dump()


def fetch_contractor_dossiers(
    companies: list[str],
    *,
    lookback_days: int = 365,
    max_awards: int = 10,
    include_grants: bool = False,
    sam_api_key: str | None = None,
    http_get: Callable[..., dict[str, Any]] | None = None,
    http_post: Callable[..., dict[str, Any]] | None = None,
    sec_http_get: Callable[..., dict[str, Any]] | None = None,
    user_agent: str = "GovContractorDossier/1.0 (ops@example.com)",
    today: datetime.date | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(user_agent, str) or not user_agent.strip() or "@" not in user_agent:
        raise ValueError("user_agent must be a non-empty string containing '@'")

    bounded_lookback = max(30, min(1095, int(lookback_days)))
    bounded_awards = max(1, min(25, int(max_awards)))
    get_fn = http_get or default_http_get
    post_fn = http_post or default_http_post
    end_date = today or datetime.datetime.now(datetime.timezone.utc).date()

    results: list[dict[str, Any]] = []
    for raw_company in companies:
        query = str(raw_company).strip()
        if not query:
            results.append(
                ContractorDossier(
                    query=str(raw_company),
                    status="not_found",
                    billable=False,
                    lookback_days=bounded_lookback,
                    sam_status="skipped_no_api_key" if not sam_api_key else "error",
                    sources_queried=[],
                ).model_dump()
            )
            continue
        results.append(
            _fetch_single_dossier(
                query,
                lookback_days=bounded_lookback,
                max_awards=bounded_awards,
                include_grants=bool(include_grants),
                sam_api_key=sam_api_key,
                post_fn=post_fn,
                get_fn=get_fn,
                sec_http_get=sec_http_get,
                user_agent=user_agent,
                end_date=end_date,
            )
        )
    return results
