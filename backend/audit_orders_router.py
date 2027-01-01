"""backend/audit_orders_router.py — the paid-audit checkout, in test mode.

Admin-only on purpose: there is no public checkout until the operator is a registered seller.

  GET  /api/audit-orders                      the offer and the newest orders
  POST /api/audit-orders                      open an order
  POST /api/audit-orders/{order_id}/pay       confirm the payment and start the audit
  POST /api/audit-orders/{order_id}/rerun     run a paid audit that did not finish again
  GET  /api/audit-orders/{order_id}/report    the delivered PDF
"""
from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from packages.config import storefront_settings
from services import audit_orders
from services.paypal_sandbox import CURRENCY, NotApproved, PayPalError


class Checkout(BaseModel):
    """The offer and its orders."""

    test_mode: bool = True
    payments_enabled: bool
    price_cents: int
    currency: str = CURRENCY
    paypal_sandbox: bool
    orders: list[audit_orders.Order]


async def _answer(call: Any) -> Any:
    try:
        return await call
    except KeyError:
        raise HTTPException(status_code=404, detail="Order or report not found") from None
    except (audit_orders.OrderError, NotApproved) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PayPalError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def build_audit_orders_router(get_current_user: Callable[..., Any]) -> APIRouter:
    """The router, bound to the app's one auth dependency."""

    async def admin(user: dict = Depends(get_current_user)) -> dict:
        from backend.company_api import _is_admin

        if not user or not _is_admin(user):
            raise HTTPException(status_code=403, detail="Admin role required")
        return user

    router = APIRouter(prefix="/api/audit-orders", tags=["audit-orders"], dependencies=[Depends(admin)])

    @router.get("", response_model=Checkout)
    async def checkout() -> Checkout:
        return Checkout(payments_enabled=storefront_settings.audit_payments_enabled(),
                        price_cents=storefront_settings.audit_price_cents(),
                        paypal_sandbox=storefront_settings.paypal_sandbox_credentials() is not None,
                        orders=await audit_orders.list_orders())

    @router.post("", response_model=audit_orders.Order, status_code=201)
    async def create(request: audit_orders.OrderRequest) -> audit_orders.Order:
        return await _answer(audit_orders.create(request))

    @router.post("/{order_id}/pay", response_model=audit_orders.Order)
    async def pay(order_id: str) -> audit_orders.Order:
        return await _answer(audit_orders.pay(order_id))

    @router.post("/{order_id}/rerun", response_model=audit_orders.Order)
    async def rerun(order_id: str) -> audit_orders.Order:
        return await _answer(audit_orders.rerun(order_id))

    @router.get("/{order_id}/report")
    async def report(order_id: str) -> Response:
        pdf = await _answer(audit_orders.report_pdf(order_id))
        return Response(pdf, media_type="application/pdf", headers={
            "Content-Disposition": f'attachment; filename="{order_id}.pdf"', "Cache-Control": "no-store"})

    return router
