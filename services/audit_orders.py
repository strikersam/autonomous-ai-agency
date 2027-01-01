"""services/audit_orders.py — a paid site audit from order to delivered report.

``awaiting_payment → paid → auditing → delivered`` (or ``failed``, which can be run again
without paying again). Test mode only: a payment is PayPal's sandbox or a simulation, and every
report says so. A report is delivered only if the crawl really read the site.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import secrets
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_core import PydanticCustomError

from db import get_store
from models.seo_audit import SeoAuditReport, SeoAuditRequest
from packages.config import storefront_settings
from services import paypal_sandbox
from services.audit_fix_groups import EMPTY_PAGE_WORDS
from services.audit_order_pdf import render_order_pdf
from services.seo_audit import SeoAuditEngine
from services.seo_code_audit import CodeAudit, audit_repository, parse_repo
from services.seo_fetch import browser_backend_available

log = logging.getLogger("qwen-proxy")

_MAX_PAGES = 50
_AUDIT_TIMEOUT_S = 15 * 60
_running: dict[str, asyncio.Task[None]] = {}  # strong references; also "is it running here"
_locks: dict[str, asyncio.Lock] = {}

Status = Literal["awaiting_payment", "paid", "auditing", "delivered", "failed"]


class OrderError(Exception):
    """The order cannot do that now. The message is safe to show."""


class OrderRequest(BaseModel):
    """What a business gives to buy an audit."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    business_name: str = Field(min_length=2, max_length=120)
    country: str = Field(pattern=r"^[A-Z]{2}$", description="ISO country code of the business")
    website_url: str = Field(max_length=500)
    repo_url: str = Field(default="", max_length=200, description="Optional public GitHub repository")

    @field_validator("website_url")
    @classmethod
    def _public_website(cls, value: str) -> str:
        from agent.web_reach import unsafe_target_reason

        if not value.startswith(("http://", "https://")) or unsafe_target_reason(value):
            raise PydanticCustomError("website_url", "Enter the address of a public website")
        SeoAuditRequest(website_url=value)
        return value

    @field_validator("repo_url")
    @classmethod
    def _github_repo(cls, value: str) -> str:
        try:
            return f"https://github.com/{parse_repo(value)}" if value else ""
        except ValueError as exc:
            raise PydanticCustomError("repo_url", "{reason}", {"reason": str(exc)}) from exc


class Order(BaseModel):
    """One order as the dashboard shows it."""

    model_config = ConfigDict(extra="ignore")

    order_id: str
    business_name: str
    country: str
    website_url: str
    repo_url: str = ""
    price_cents: int
    currency: str = paypal_sandbox.CURRENCY
    payment: Literal["paypal_sandbox", "simulated"]
    status: Status = "awaiting_payment"
    approve_url: str = ""
    health_score: float | None = None
    pages_crawled: int = 0
    code_findings: int | None = None
    note: str = ""
    created_at: str
    paid_at: str = ""
    delivered_at: str = ""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _lock(order_id: str) -> asyncio.Lock:
    return _locks.setdefault(order_id, asyncio.Lock())


async def _document(order_id: str) -> dict[str, Any]:
    doc = await get_store().audit_orders.find_one({"_id": order_id})
    if doc is None:
        raise KeyError(order_id)
    return doc


async def _save(order_id: str, **fields: Any) -> None:
    await get_store().audit_orders.update_one({"_id": order_id}, {"$set": fields})


def _view(doc: dict[str, Any]) -> Order:
    order = Order(**doc)
    if order.status == "auditing" and order.order_id not in _running:
        # The process that ran it is gone; the buyer keeps the paid order.
        order.status, order.note = "failed", "The audit was interrupted. Run it again."
    return order


def _require_payments_on() -> None:
    if not storefront_settings.audit_payments_enabled():
        raise OrderError("Payments are turned off. An admin can turn them on in Settings, Platform controls.")


async def create(request: OrderRequest) -> Order:
    """Open an order and, when the sandbox is configured, its PayPal payment."""
    _require_payments_on()
    order_id = f"audit-{secrets.token_hex(8)}"
    cents = storefront_settings.audit_price_cents()
    doc: dict[str, Any] = {"_id": order_id, "order_id": order_id, **request.model_dump(),
                           "price_cents": cents, "currency": paypal_sandbox.CURRENCY,
                           "payment": "simulated", "status": "awaiting_payment", "created_at": _now()}
    if storefront_settings.paypal_sandbox_credentials():
        paypal_id, link = await paypal_sandbox.create_order(order_id, cents, f"Website audit of {request.website_url}")
        doc |= {"payment": "paypal_sandbox", "paypal_id": paypal_id, "approve_url": link}
    await get_store().audit_orders.insert_one(doc)
    return _view(doc)


async def get(order_id: str) -> Order:
    """One order; ``KeyError`` when unknown."""
    return _view(await _document(order_id))


async def list_orders(limit: int = 50) -> list[Order]:
    """The newest orders first."""
    docs = await get_store().audit_orders.find({}).sort("created_at", -1).limit(limit).to_list(length=limit)
    return [_view(doc) for doc in docs]


async def pay(order_id: str) -> Order:
    """Confirm the payment, then start the audit. Paying twice is harmless."""
    async with _lock(order_id):
        doc = await _document(order_id)
        if doc["status"] != "awaiting_payment":
            return _view(doc)
        _require_payments_on()
        if doc["payment"] == "paypal_sandbox":
            await paypal_sandbox.capture(doc["paypal_id"], order_id, doc["price_cents"])
        await _save(order_id, status="paid", paid_at=_now())
        await _start(order_id)
    return await get(order_id)


async def rerun(order_id: str) -> Order:
    """Run a paid audit again after a failure or an interruption."""
    async with _lock(order_id):
        order = _view(await _document(order_id))
        if order.status not in {"paid", "failed"}:
            raise OrderError("Only a paid audit that did not finish can be run again.")
        await _start(order_id)
    return await get(order_id)


async def _start(order_id: str) -> None:
    await _save(order_id, status="auditing", note="")
    task = asyncio.create_task(_fulfil(order_id))
    _running[order_id] = task
    task.add_done_callback(lambda _: _running.pop(order_id, None))


async def report_pdf(order_id: str) -> bytes:
    """The delivered PDF; ``KeyError`` when there is none."""
    await _document(order_id)
    doc = await get_store().audit_order_reports.find_one({"_id": order_id})
    if doc is None:
        raise KeyError(order_id)
    return base64.b64decode(doc["pdf_base64"])


async def _fulfil(order_id: str) -> None:
    """Crawl, read the code, render and store the report. Never raises."""
    try:
        doc = await _document(order_id)
        async with asyncio.timeout(_AUDIT_TIMEOUT_S):
            report = await crawl(doc["website_url"], order_id)
            code, note = await _code(doc["repo_url"], report)
        pdf = await asyncio.to_thread(render_order_pdf, report, code, doc["business_name"], note)
        store = get_store()
        await store.audit_order_reports.update_one(
            {"_id": order_id}, {"$set": {"pdf_base64": base64.b64encode(pdf).decode()}}, upsert=True)
        await _save(order_id, status="delivered", delivered_at=_now(), note=note,
                    health_score=report.health_score, pages_crawled=len(report.pages),
                    code_findings=len(code.findings) if code else None)
    except OrderError as exc:
        await _fail(order_id, str(exc))
    except TimeoutError:
        await _fail(order_id, "The audit took too long.")
    except Exception:  # noqa: BLE001 - a background task records its failure
        log.exception("Audit order %s failed", order_id)
        await _fail(order_id, "The audit could not be completed.")


async def _fail(order_id: str, note: str) -> None:
    try:
        await _save(order_id, status="failed", note=note)
    except Exception:  # noqa: BLE001 - _view reports a lost task as interrupted
        log.exception("Audit order %s: could not record its failure", order_id)


async def _code(repo_url: str, report: SeoAuditReport) -> tuple[CodeAudit | None, str]:
    """The deeper code audit. A repository problem does not lose the website audit."""
    if not repo_url:
        return None, ""
    from services.seo_code_audit import CodeAuditError

    try:
        return await audit_repository(repo_url, report), ""
    except CodeAuditError as exc:
        return None, f"The code was not audited: {exc}"


def _read_nothing(report: SeoAuditReport) -> bool:
    """Most pages came back without text: an app that needs JavaScript, seen without it."""
    pages = [p for p in report.pages if p.status_code == 200 and "html" in p.content_type]
    return 2 * sum(p.word_count >= EMPTY_PAGE_WORDS for p in pages) < max(len(pages), 1)


async def crawl(url: str, audit_id: str) -> SeoAuditReport:
    """Audit *url*, in a real browser when the plain pages hold no text."""
    report: SeoAuditReport | None = None
    for mode in ("auto", "browser"):
        if mode == "browser" and browser_backend_available() is None:
            break
        report = await SeoAuditEngine().run(
            SeoAuditRequest(website_url=url, max_pages=_MAX_PAGES, fetch_mode=mode),
            company_id="audit-order", audit_id=audit_id)
        if report.status == "success" and not _read_nothing(report):
            return report
    if report is None or report.status != "success" or not report.pages_crawled:
        raise OrderError("The website could not be read. Nothing was delivered.")
    raise OrderError("The website's pages came back without text, so a report would be wrong. "
                     "Nothing was delivered.")
