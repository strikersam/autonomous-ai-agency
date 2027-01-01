"""The paid-audit checkout (services/audit_orders.py): test mode, one audit per paid order."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.audit_orders_router import build_audit_orders_router
from models.seo_audit import SeoAuditReport, SeoAuditRequest
from packages.storage.sqlite import SQLiteStore
from services import audit_orders, paypal_sandbox
from services.audit_order_pdf import render_order_pdf
from services.seo_audit import SeoAuditEngine
from services.seo_code_audit import CodeAudit, CodeAuditError, CodeFinding

PAGE = "<html lang='en'><head><title>Acme</title></head><body><h1>Acme</h1><p>" + "word " * 60 + "</p></body></html>"
EMPTY = "<html><head><title>App</title></head><body><div id='root'></div></body></html>"
_AsyncClient = httpx.AsyncClient


async def _report(html: str, url: str = "https://acme.example/") -> SeoAuditReport:
    def site(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, html=html)
        return httpx.Response(404)

    return await SeoAuditEngine(transport=httpx.MockTransport(site)).run(
        SeoAuditRequest(website_url=url, max_pages=5), company_id="c", audit_id="a")


@pytest_asyncio.fixture
async def shop(monkeypatch, tmp_path):
    """Orders on a real SQLite store, a fake website and a public-looking address."""
    store = SQLiteStore(str(tmp_path / "orders.db"))
    monkeypatch.setattr(audit_orders, "get_store", lambda: store)
    monkeypatch.setattr("agent.web_reach.unsafe_target_reason", lambda url: "private" if "10.0." in url else "")
    monkeypatch.delenv("PAYPAL_SANDBOX_CLIENT_ID", raising=False)
    monkeypatch.delenv("PAYPAL_SANDBOX_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("AUDIT_PAYMENTS_ENABLED", "true")
    crawls: list[str] = []

    async def crawl(url: str, audit_id: str) -> SeoAuditReport:
        crawls.append(audit_id)
        return await _report(PAGE)

    monkeypatch.setattr(audit_orders, "crawl", crawl)
    yield crawls
    for task in list(audit_orders._running.values()):
        task.cancel()
    audit_orders._running.clear()
    audit_orders._locks.clear()


def _order(**extra) -> audit_orders.OrderRequest:
    return audit_orders.OrderRequest(**{"business_name": "Acme <b>& Sons", "country": "IT",
                                        "website_url": "https://acme.example", **extra})


async def _finish(order_id: str) -> audit_orders.Order:
    await asyncio.gather(*audit_orders._running.values())
    return await audit_orders.get(order_id)


@pytest.mark.asyncio
async def test_simulated_payment_delivers_one_report(shop):
    order = await audit_orders.create(_order())
    assert (order.status, order.payment, order.price_cents) == ("awaiting_payment", "simulated", 19900)
    assert shop == []  # nothing runs before the payment
    results = await asyncio.gather(*(audit_orders.pay(order.order_id) for _ in range(3)))
    assert {r.status for r in results} == {"auditing"}
    order = await _finish(order.order_id)
    assert order.status == "delivered" and order.code_findings is None
    assert shop == [order.order_id]
    assert (await audit_orders.report_pdf(order.order_id)).startswith(b"%PDF")
    assert [o.order_id for o in await audit_orders.list_orders()] == [order.order_id]


@pytest.mark.asyncio
async def test_a_repository_makes_the_audit_deeper(shop, monkeypatch):
    seen = []

    async def read(repo_url, live):
        seen.append(repo_url)
        return CodeAudit(repo="a/b", files_scanned=4, findings=[CodeFinding(
            check_code="x", name="X", priority="high", file="index.html", line=3, how_to_fix="fix", seen_live=True)])

    monkeypatch.setattr(audit_orders, "audit_repository", read)
    order = await audit_orders.create(_order(repo_url="https://github.com/a/b.git"))
    await audit_orders.pay(order.order_id)
    order = await _finish(order.order_id)
    assert (seen, order.code_findings) == (["https://github.com/a/b"], 1)


@pytest.mark.asyncio
async def test_a_repository_problem_keeps_the_website_audit(shop, monkeypatch):
    async def read(repo_url, live):
        raise CodeAuditError("The repository was not found.")

    monkeypatch.setattr(audit_orders, "audit_repository", read)
    order = await audit_orders.create(_order(repo_url="https://github.com/a/b"))
    await audit_orders.pay(order.order_id)
    order = await _finish(order.order_id)
    assert order.status == "delivered" and order.code_findings is None
    assert "not audited: The repository was not found." in order.note


@pytest.mark.asyncio
async def test_a_failed_audit_can_run_again_without_paying_again(shop, monkeypatch):
    working = audit_orders.crawl

    async def broken(url, audit_id):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(audit_orders, "crawl", broken)
    order = await audit_orders.create(_order())
    with pytest.raises(audit_orders.OrderError):
        await audit_orders.rerun(order.order_id)  # not paid yet
    await audit_orders.pay(order.order_id)
    order = await _finish(order.order_id)
    assert (order.status, order.note) == ("failed", "The audit could not be completed.")
    with pytest.raises(KeyError):
        await audit_orders.report_pdf(order.order_id)
    monkeypatch.setattr(audit_orders, "crawl", working)
    await audit_orders.rerun(order.order_id)
    assert (await _finish(order.order_id)).status == "delivered"


@pytest.mark.asyncio
async def test_an_audit_lost_in_a_restart_can_run_again(shop):
    order = await audit_orders.create(_order())
    await audit_orders._save(order.order_id, status="auditing")
    assert (await audit_orders.get(order.order_id)).status == "failed"
    await audit_orders.rerun(order.order_id)
    assert (await _finish(order.order_id)).status == "delivered"


@pytest.mark.parametrize("extra", [
    {"website_url": "http://10.0.0.1/"}, {"website_url": "ftp://acme.example"}, {"country": "Italy"},
    {"repo_url": "https://gitlab.com/a/b"}, {"repo_url": "https://github.com/a/b/../../c"},
    {"repo_url": "https://user:pw@github.com/a/b"}, {"price_cents": 1},
])
def test_bad_orders_are_refused(extra, monkeypatch):
    monkeypatch.setattr("agent.web_reach.unsafe_target_reason", lambda url: "private" if "10.0." in url else "")
    with pytest.raises(ValidationError):
        _order(**extra)


@pytest.mark.asyncio
@pytest.mark.parametrize("modes, pages, outcome", [
    ([], [PAGE], "success"),
    (["browser"], [EMPTY, PAGE], "success"),  # a JavaScript app is read in a browser
    (["browser"], [EMPTY, EMPTY], "without text"),  # never sell a report about blank pages
])
async def test_crawl_reads_text_or_refuses(monkeypatch, modes, pages, outcome):
    used = []

    class Engine:
        async def run(self, request, *, company_id, audit_id):
            used.append(request.fetch_mode)
            return await _report(pages[len(used) - 1])

    monkeypatch.setattr(audit_orders, "SeoAuditEngine", Engine)
    monkeypatch.setattr(audit_orders, "browser_backend_available", lambda: "local")
    if outcome == "success":
        assert (await audit_orders.crawl("https://acme.example", "a")).status == "success"
    else:
        with pytest.raises(audit_orders.OrderError, match=outcome):
            await audit_orders.crawl("https://acme.example", "a")
    assert used == ["auto", *modes]


# --- PayPal sandbox -------------------------------------------------------------------------

class FakePayPal:
    """PayPal's sandbox: one order that can be approved, captured or short-paid."""

    def __init__(self, monkeypatch) -> None:
        self.approved, self.value, self.captured, self.requests = False, "199.00", False, []
        self.custom_id = ""
        monkeypatch.setenv("PAYPAL_SANDBOX_CLIENT_ID", "id")
        monkeypatch.setenv("PAYPAL_SANDBOX_CLIENT_SECRET", "secret")
        monkeypatch.setattr(paypal_sandbox.httpx, "AsyncClient",
                            lambda **kw: _AsyncClient(**{"transport": httpx.MockTransport(self.answer), **kw}))

    def order(self) -> dict:
        return {"id": "PP1", "status": "COMPLETED", "purchase_units": [{"payments": {"captures": [{
            "status": "COMPLETED", "custom_id": self.custom_id,
            "amount": {"currency_code": "EUR", "value": self.value}}]}}]}

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "api-m.sandbox.paypal.com"
        path = request.url.path
        if path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "t"})
        if path == "/v2/checkout/orders":
            self.custom_id = json.loads(request.content)["purchase_units"][0]["custom_id"]
            return httpx.Response(200, json={"id": "PP1", "links": [
                {"rel": "payer-action", "href": "https://www.sandbox.paypal.com/checkoutnow?token=PP1"}]})
        if request.method == "GET":
            return httpx.Response(200, json=self.order())
        if not self.approved:
            return httpx.Response(422, json={"details": [{"issue": "ORDER_NOT_APPROVED"}]})
        if self.captured:
            return httpx.Response(422, json={"details": [{"issue": "ORDER_ALREADY_CAPTURED"}]})
        self.captured = True
        return httpx.Response(201, json=self.order())


@pytest.mark.asyncio
async def test_sandbox_payment_must_be_approved_and_complete(shop, monkeypatch):
    paypal = FakePayPal(monkeypatch)
    order = await audit_orders.create(_order())
    assert order.payment == "paypal_sandbox" and order.approve_url.startswith("https://www.sandbox.paypal.com/")
    with pytest.raises(paypal_sandbox.NotApproved):
        await audit_orders.pay(order.order_id)
    paypal.approved, paypal.value = True, "1.00"
    with pytest.raises(paypal_sandbox.PayPalError):
        await audit_orders.pay(order.order_id)
    assert (await audit_orders.get(order.order_id)).status == "awaiting_payment" and shop == []
    paypal.value = "199.00"  # the lost reply of a capture that did go through
    assert (await audit_orders.pay(order.order_id)).status == "auditing"
    assert (await _finish(order.order_id)).status == "delivered"


@pytest.mark.asyncio
async def test_a_payment_for_another_order_does_not_count(shop, monkeypatch):
    paypal = FakePayPal(monkeypatch)
    order = await audit_orders.create(_order())
    paypal.approved, paypal.custom_id = True, "audit-other"
    with pytest.raises(paypal_sandbox.PayPalError):
        await audit_orders.pay(order.order_id)
    assert shop == []


# --- report and API -------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pdf_renders_hostile_text():
    report = await _report(PAGE)
    nasty = "</para><b>&\x00" + "é" * 300
    code = CodeAudit(repo="a/b", files_scanned=1, truncated=True, findings=[CodeFinding(
        check_code="x", name=nasty, priority="low", file=nasty, how_to_fix=nasty, seen_live=False)] * 90)
    assert render_order_pdf(report, code, nasty, nasty).startswith(b"%PDF")


def test_every_route_is_admin_only(monkeypatch):
    user = {"value": {"role": "user", "email": "a@b.c"}}
    app = FastAPI()
    app.include_router(build_audit_orders_router(lambda: user["value"]))
    client = TestClient(app)
    calls = [("GET", ""), ("POST", ""), ("POST", "/x/pay"), ("POST", "/x/rerun"), ("GET", "/x/report")]
    for method, path in calls:
        assert client.request(method, f"/api/audit-orders{path}").status_code == 403

    async def missing(order_id):
        raise KeyError(order_id)

    user["value"] = {"role": "admin", "email": "a@b.c"}
    monkeypatch.setattr(audit_orders, "pay", missing)
    assert client.post("/api/audit-orders/x/pay").status_code == 404


def test_the_server_mounts_the_checkout_behind_login(client):
    assert client.get("/api/audit-orders").status_code == 401


@pytest.mark.asyncio
async def test_payments_are_off_until_an_admin_turns_them_on(shop, monkeypatch):
    waiting, done = await audit_orders.create(_order()), await audit_orders.create(_order())
    await audit_orders.pay(done.order_id)
    await _finish(done.order_id)
    monkeypatch.delenv("AUDIT_PAYMENTS_ENABLED")
    with pytest.raises(audit_orders.OrderError, match="turned off"):
        await audit_orders.create(_order())
    with pytest.raises(audit_orders.OrderError, match="turned off"):
        await audit_orders.pay(waiting.order_id)
    assert (await audit_orders.get(waiting.order_id)).status == "awaiting_payment"
    assert (await audit_orders.report_pdf(done.order_id)).startswith(b"%PDF")
    await audit_orders._save(done.order_id, status="failed")
    await audit_orders.rerun(done.order_id)  # already paid
    assert (await _finish(done.order_id)).status == "delivered"


def test_the_payment_switch_is_a_live_control_that_starts_off():
    from packages.config.control_catalogue import CONTROLS

    control = next(c for c in CONTROLS if c.key == "AUDIT_PAYMENTS_ENABLED")
    assert (control.live, control.default) == (True, "false")


def test_price_override_is_live(monkeypatch):
    from packages.config.control_catalogue import CONTROLS
    from packages.config.storefront_settings import audit_price_cents

    assert next(c for c in CONTROLS if c.key == "AUDIT_PRICE_EUR").live
    monkeypatch.setenv("AUDIT_PRICE_EUR", "249")
    assert audit_price_cents() == 24900
