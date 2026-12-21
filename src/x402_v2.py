"""Minimal x402 v2 helpers for Base USDC payments."""

from __future__ import annotations

import base64
import json
import os
from typing import Any

import httpx

BASE_USDC_ASSET = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
BASE_CAIP2_NETWORK = "eip155:8453"
DEFAULT_FACILITATOR_URL = "https://x402.org/facilitator"
UNIT_AMOUNT_ATOMIC = 20000


def count_unique_companies(companies: list[str]) -> int:
    if not companies:
        return 0
    seen = {str(item).strip().upper() for item in companies if str(item).strip()}
    return max(1, len(seen))


def build_payment_required_payload(
    resource: str, pay_to: str, unique_company_count: int
) -> dict:
    return {
        "x402Version": 2,
        "resource": resource,
        "accepts": [
            {
                "scheme": "exact",
                "network": BASE_CAIP2_NETWORK,
                "amount": str(UNIT_AMOUNT_ATOMIC * unique_company_count),
                "asset": BASE_USDC_ASSET,
                "payTo": pay_to,
                "maxTimeoutSeconds": 60,
            }
        ],
    }


def encode_payment_required(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def decode_payment_signature(header_value: str) -> dict:
    text = header_value.strip()
    candidates = [text, text + "=" * ((4 - len(text) % 4) % 4)]
    for candidate in candidates:
        try:
            decoded = base64.b64decode(candidate).decode("utf-8")
            parsed = json.loads(decoded)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("Payment signature must decode to a JSON object")
    return parsed


async def post_json(url: str, payload: dict) -> dict:
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object response")
    return data


def _facilitator_base(facilitator_url: str | None) -> str:
    base = (
        facilitator_url
        or os.getenv("X402_FACILITATOR_URL")
        or os.getenv("FACILITATOR_URL")
        or DEFAULT_FACILITATOR_URL
    )
    return base.rstrip("/")


async def verify_and_settle(
    payment_signature: str,
    payment_required: dict,
    facilitator_url: str | None = None,
) -> tuple[bool, str]:
    base = _facilitator_base(facilitator_url)
    try:
        payment_payload: Any = decode_payment_signature(payment_signature)
    except Exception:
        payment_payload = payment_signature

    accepts = payment_required.get("accepts") or []
    requirement = accepts[0] if accepts else {}
    request_body = {
        "x402Version": payment_required.get("x402Version", 2),
        "paymentPayload": payment_payload,
        "paymentRequirements": requirement,
    }

    try:
        verify_result = await post_json(f"{base}/verify", request_body)
    except Exception as exc:  # noqa: BLE001
        return False, f"verify_error: {exc}"
    if verify_result.get("isValid") is not True:
        reason = (
            verify_result.get("invalidReason")
            or verify_result.get("reason")
            or "payment_invalid"
        )
        return False, str(reason)

    try:
        settle_result = await post_json(f"{base}/settle", request_body)
    except Exception as exc:  # noqa: BLE001
        return False, f"settle_error: {exc}"
    if settle_result.get("success") is False:
        reason = (
            settle_result.get("errorReason")
            or settle_result.get("error")
            or settle_result.get("reason")
            or "settlement_failed"
        )
        return False, str(reason)

    return True, "settled"
