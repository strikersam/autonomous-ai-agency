"""services/paypal_sandbox.py — PayPal Orders v2, sandbox only.

The host is a constant, so no setting can turn this into real payments. Going live is a
separate, reviewed change: it needs a business account and a registered seller.

A payment counts only when PayPal itself says the capture is ``COMPLETED`` for the exact
amount, currency and order it was opened for; nothing the browser sends is trusted.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from packages.config.storefront_settings import paypal_sandbox_credentials

log = logging.getLogger("qwen-proxy")

_API = "https://api-m.sandbox.paypal.com"
_APPROVE_PREFIX = "https://www.sandbox.paypal.com/"
CURRENCY = "EUR"


class PayPalError(Exception):
    """PayPal refused or could not be reached. The message is safe to show."""


class NotApproved(PayPalError):
    """The buyer has not approved the payment yet."""


def _amount(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


async def _call(method: str, path: str, *, request_id: str = "", body: dict[str, Any] | None = None,
                ) -> tuple[int, dict[str, Any]]:
    credentials = paypal_sandbox_credentials()
    if credentials is None:
        raise PayPalError("The PayPal sandbox is not configured.")
    try:
        async with httpx.AsyncClient(base_url=_API, timeout=20.0) as client:
            token = await client.post("/v1/oauth2/token", auth=credentials,
                                      data={"grant_type": "client_credentials"})
            if token.status_code != 200:
                raise PayPalError("PayPal did not accept the sandbox credentials.")
            headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
            if request_id:
                headers["PayPal-Request-Id"] = request_id  # a retry repeats, never doubles
            reply = await client.request(method, path, headers=headers, json=body)
        data = reply.json() if reply.content else {}
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.warning("PayPal sandbox call failed: %s", type(exc).__name__)
        raise PayPalError("The PayPal sandbox could not be reached.") from exc
    return reply.status_code, data if isinstance(data, dict) else {}


async def create_order(order_id: str, cents: int, description: str) -> tuple[str, str]:
    """Open a payment; returns PayPal's order id and the page where the buyer approves it."""
    status, data = await _call("POST", "/v2/checkout/orders", request_id=f"create-{order_id}", body={
        "intent": "CAPTURE",
        "purchase_units": [{
            "custom_id": order_id, "description": description[:127],
            "amount": {"currency_code": CURRENCY, "value": _amount(cents)},
        }],
        "payment_source": {"paypal": {"experience_context": {
            "shipping_preference": "NO_SHIPPING", "user_action": "PAY_NOW"}}},
    })
    link = next((str(x.get("href")) for x in data.get("links") or []
                 if x.get("rel") in {"approve", "payer-action"}), "")
    if status not in (200, 201) or not data.get("id") or not link.startswith(_APPROVE_PREFIX):
        log.warning("PayPal sandbox order refused: HTTP %s %s", status, data.get("name"))
        raise PayPalError("PayPal did not open the payment.")
    return str(data["id"]), link


def _is_paid(data: dict[str, Any], order_id: str, cents: int) -> bool:
    if data.get("status") != "COMPLETED":
        return False
    for unit in data.get("purchase_units") or []:
        for capture in (unit.get("payments") or {}).get("captures") or []:
            amount = capture.get("amount") or {}
            if (capture.get("status") == "COMPLETED"
                    and (capture.get("custom_id") or unit.get("custom_id")) == order_id
                    and amount.get("currency_code") == CURRENCY
                    and amount.get("value") == _amount(cents)):
                return True
    return False


async def capture(paypal_id: str, order_id: str, cents: int) -> None:
    """Take an approved payment. Returns only when PayPal confirms it in full."""
    path = f"/v2/checkout/orders/{paypal_id}"
    # No request id: PayPal captures an order once anyway, and an id could replay an old refusal.
    status, data = await _call("POST", f"{path}/capture", body={})
    issues = {d.get("issue") for d in data.get("details") or [] if isinstance(d, dict)}
    if "ORDER_NOT_APPROVED" in issues:
        raise NotApproved("The payment is not approved in PayPal yet.")
    # Already captured, or a short capture reply: read the order itself.
    if not _is_paid(data, order_id, cents):
        status, data = await _call("GET", path)
    if not _is_paid(data, order_id, cents):
        log.warning("PayPal sandbox capture not complete: HTTP %s %s", status, sorted(map(str, issues)))
        raise PayPalError("PayPal has not confirmed the full payment.")
