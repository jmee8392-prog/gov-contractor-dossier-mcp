"""Federal Contractor Diligence Dossier HTTP/MCP server with Apify billing and x402 v2 gating."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
from typing import Any, AsyncIterator

from apify import Actor
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from src import x402_v2
from src.contractor_dossier import fetch_contractor_dossiers

try:
    from mcp.server.lowlevel import Server
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from mcp.server.transport_security import TransportSecuritySettings
    import mcp.types as types
except Exception:  # pragma: no cover
    Server = None  # type: ignore[assignment]
    StreamableHTTPSessionManager = None  # type: ignore[assignment]
    TransportSecuritySettings = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]


_DEFAULT_USER_AGENT = "GovContractorDossier/1.0 (ops@example.com)"
_TOOL_NAME = "get_contractor_dossiers"

_mcp_call_context: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(
    "mcp_call_context", default={}
)


def _validate_request_args(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    companies = payload.get("companies")
    if not isinstance(companies, list) or not (1 <= len(companies) <= 20):
        return None, "companies must be a list of 1 to 20 company names, UEIs, or tickers"
    cleaned_companies = [str(c) for c in companies]

    raw_lookback = payload.get("lookbackDays", 365)
    if isinstance(raw_lookback, bool):
        return None, "lookbackDays must be an integer between 30 and 1095"
    try:
        lookback_days = int(raw_lookback)
    except (TypeError, ValueError):
        return None, "lookbackDays must be an integer between 30 and 1095"
    if not (30 <= lookback_days <= 1095):
        return None, "lookbackDays must be between 30 and 1095"

    raw_max_awards = payload.get("maxAwardsPerCompany", 10)
    if isinstance(raw_max_awards, bool):
        return None, "maxAwardsPerCompany must be an integer between 1 and 25"
    try:
        max_awards = int(raw_max_awards)
    except (TypeError, ValueError):
        return None, "maxAwardsPerCompany must be an integer between 1 and 25"
    if not (1 <= max_awards <= 25):
        return None, "maxAwardsPerCompany must be between 1 and 25"

    include_grants = bool(payload.get("includeGrants", False))
    raw_sam_key = payload.get("samApiKey")
    sam_api_key = str(raw_sam_key) if isinstance(raw_sam_key, str) and raw_sam_key.strip() else None

    return {
        "companies": cleaned_companies,
        "lookback_days": lookback_days,
        "max_awards": max_awards,
        "include_grants": include_grants,
        "sam_api_key": sam_api_key,
    }, None


async def execute_dossiers(
    companies: list[str],
    lookback_days: int = 365,
    max_awards: int = 10,
    include_grants: bool = False,
    sam_api_key: str | None = None,
    *,
    request_id: str | None = None,
    bill_with_apify: bool = True,
    user_agent: str | None = None,
) -> dict[str, Any]:
    resolved_ua = (
        user_agent
        or os.getenv("SEC_USER_AGENT")
        or os.getenv("SEC_EDGAR_USER_AGENT")
        or _DEFAULT_USER_AGENT
    )
    results = await asyncio.to_thread(
        fetch_contractor_dossiers,
        companies,
        lookback_days=lookback_days,
        max_awards=max_awards,
        include_grants=include_grants,
        sam_api_key=sam_api_key,
        user_agent=resolved_ua,
    )

    items: list[dict[str, Any]] = []
    billed_count = 0
    unbilled_errors = 0

    for idx, item in enumerate(results):
        if item.get("status") in {"ok", "partial"} and item.get("billable") is True:
            if bill_with_apify:
                entity_key = (
                    item.get("uei")
                    or item.get("sec_cik")
                    or f"q-{idx}-{str(item.get('query', '')).strip().upper()}"
                )
                charge_res = await Actor.charge(
                    event_name="contractor-dossier",
                    count=1,
                    request_id=request_id,
                    idempotency_key=f"{request_id or 'batch'}:{entity_key}",
                )
                if charge_res.charged_count > 0:
                    items.append(item)
                    billed_count += 1
                if charge_res.event_charge_limit_reached or charge_res.charged_count == 0:
                    break
            else:
                items.append(item)
                billed_count += 1
        else:
            items.append(item)
            unbilled_errors += 1

    return {
        "items": items,
        "billingSummary": {
            "requested": len(companies),
            "billedCount": billed_count,
            "unbilledErrors": unbilled_errors,
        },
    }


def _x402_pay_to() -> str | None:
    return os.getenv("X402_PAY_TO") or None


def _x402_active() -> bool:
    return bool(_x402_pay_to()) and not bool(os.getenv("APIFY_IS_AT_HOME"))


def _payment_required_response(
    payment_required: dict[str, Any],
    reason: str | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "error": "payment_required",
        "x402Version": payment_required.get("x402Version", 2),
        "resource": payment_required.get("resource"),
        "accepts": payment_required.get("accepts", []),
    }
    if reason:
        body["reason"] = reason
    return JSONResponse(
        body,
        status_code=402,
        headers={
            "PAYMENT-REQUIRED": x402_v2.encode_payment_required(payment_required)
        },
    )


async def _verify_payment(
    payment_signature: str, payment_required: dict[str, Any]
) -> tuple[bool, str]:
    facilitator_url = os.getenv("X402_FACILITATOR_URL") or None
    return await x402_v2.verify_and_settle(
        payment_signature, payment_required, facilitator_url=facilitator_url
    )


async def _health_endpoint(request) -> JSONResponse:
    return JSONResponse({"status": "ready"})


async def _dossiers_endpoint(request) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_body"}, status_code=400)

    args, err = _validate_request_args(payload)
    if err or args is None:
        return JSONResponse({"error": err or "invalid_arguments"}, status_code=400)

    req_id = request.headers.get("X-Actor-Request-ID")
    bill_with_apify = True

    if _x402_active():
        pay_to = _x402_pay_to()
        assert pay_to is not None
        payment_required = x402_v2.build_payment_required_payload(
            "/v1/dossiers",
            pay_to,
            x402_v2.count_unique_companies(args["companies"]),
        )
        signature = request.headers.get("PAYMENT-SIGNATURE")
        if not signature:
            return _payment_required_response(payment_required)
        ok, reason = await _verify_payment(signature, payment_required)
        if not ok:
            return _payment_required_response(payment_required, reason)
        bill_with_apify = False

    result = await execute_dossiers(
        args["companies"],
        lookback_days=args["lookback_days"],
        max_awards=args["max_awards"],
        include_grants=args["include_grants"],
        sam_api_key=args["sam_api_key"],
        request_id=req_id,
        bill_with_apify=bill_with_apify,
    )
    return JSONResponse(result)


def _extract_mcp_call_arguments(messages: list[Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("method") != "tools/call":
            continue
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        calls.append(arguments)
    return calls


def _mcp_tool_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "companies": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 20,
                "description": "Company names, 12-char UEIs, or public stock tickers.",
            },
            "lookbackDays": {
                "type": "integer",
                "default": 365,
                "minimum": 30,
                "maximum": 1095,
                "description": "Trailing lookback window in days (30 to 1095).",
            },
            "maxAwardsPerCompany": {
                "type": "integer",
                "default": 10,
                "minimum": 1,
                "maximum": 25,
                "description": "Maximum top contract awards returned per company.",
            },
            "includeGrants": {
                "type": "boolean",
                "default": False,
                "description": "Include trailing federal grant obligations query.",
            },
            "samApiKey": {
                "type": "string",
                "description": "Optional runtime SAM.gov Opportunities v2 API key.",
            },
        },
        "required": ["companies"],
    }


def create_app() -> Starlette:
    async def on_list_tools(ctx, params):
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=_TOOL_NAME,
                    description=(
                        "Return Federal Contractor Diligence Dossiers joining USAspending "
                        "awards/agencies/NAICS, SEC EDGAR 10-K revenue concentration, and optional SAM.gov open solicitations."
                    ),
                    input_schema=_mcp_tool_schema(),
                )
            ]
        )

    async def on_call_tool(ctx, params):
        if params.name != _TOOL_NAME:
            return types.CallToolResult(
                content=[
                    types.TextContent(type="text", text=f"Unknown tool: {params.name}")
                ],
                is_error=True,
            )

        arguments = params.arguments or {}
        args, err = _validate_request_args(arguments)
        if err or args is None:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=err or "Invalid arguments")],
                is_error=True,
            )

        call_ctx = _mcp_call_context.get()
        request_id = call_ctx.get("request_id")
        bill_with_apify = bool(call_ctx.get("bill_with_apify", True))

        result = await execute_dossiers(
            args["companies"],
            lookback_days=args["lookback_days"],
            max_awards=args["max_awards"],
            include_grants=args["include_grants"],
            sam_api_key=args["sam_api_key"],
            request_id=request_id,
            bill_with_apify=bill_with_apify,
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result))],
            is_error=False,
        )

    mcp_server = Server(
        "gov-contractor-dossier-mcp",
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )
    session_manager = StreamableHTTPSessionManager(
        app=mcp_server,
        stateless=True,
        json_response=True,
        security_settings=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with session_manager.run():
            yield

    async def mcp_asgi_app(scope, receive, send):
        if scope.get("type") != "http":
            await session_manager.handle_request(scope, receive, send)
            return

        body_parts: list[bytes] = []
        while True:
            event = await receive()
            if event.get("type") != "http.request":
                break
            body_parts.append(event.get("body", b""))
            if not event.get("more_body", False):
                break
        body = b"".join(body_parts)
        sent = False

        async def replay_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {
                    "type": "http.request",
                    "body": body,
                    "more_body": False,
                }
            return {"type": "http.disconnect"}

        headers = Headers(scope=scope)
        req_id = headers.get("X-Actor-Request-ID")
        bill_with_apify = True

        parsed: Any = None
        if body:
            try:
                parsed = json.loads(body)
            except Exception:
                response = JSONResponse({"error": "invalid_json"}, status_code=400)
                await response(scope, replay_receive, send)
                return
        messages = parsed if isinstance(parsed, list) else [parsed]
        call_arguments = _extract_mcp_call_arguments(messages)
        is_tools_call = bool(call_arguments)

        if is_tools_call:
            for arguments in call_arguments:
                _, err = _validate_request_args(arguments)
                if err:
                    response = JSONResponse({"error": err}, status_code=400)
                    await response(scope, replay_receive, send)
                    return

        if is_tools_call and _x402_active():
            pay_to = _x402_pay_to()
            assert pay_to is not None
            companies: list[str] = []
            for arguments in call_arguments:
                raw_companies = arguments.get("companies") or []
                companies.extend(str(v) for v in raw_companies)
            payment_required = x402_v2.build_payment_required_payload(
                "/mcp",
                pay_to,
                x402_v2.count_unique_companies(companies),
            )
            signature = headers.get("PAYMENT-SIGNATURE")
            if not signature:
                response = _payment_required_response(payment_required)
                await response(scope, replay_receive, send)
                return
            ok, reason = await _verify_payment(signature, payment_required)
            if not ok:
                response = _payment_required_response(payment_required, reason)
                await response(scope, replay_receive, send)
                return
            bill_with_apify = False

        token = _mcp_call_context.set(
            {"request_id": req_id, "bill_with_apify": bill_with_apify}
        )
        try:
            await session_manager.handle_request(scope, replay_receive, send)
        finally:
            _mcp_call_context.reset(token)

    app = Starlette(
        lifespan=lifespan,
        routes=[
            Route("/", _health_endpoint, methods=["GET"]),
            Route("/health", _health_endpoint, methods=["GET"]),
            Route("/v1/dossiers", _dossiers_endpoint, methods=["POST"]),
            Mount("/mcp", app=mcp_asgi_app),
        ],
    )
    return app
