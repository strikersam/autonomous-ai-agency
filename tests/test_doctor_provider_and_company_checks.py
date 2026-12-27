"""Deep doctor: the provider chain and company graph checks read real state."""
from __future__ import annotations

import pytest

import packages.ai.router as ai_router
import services.company_graph_store as graph_store
from handlers import diagnostics
from packages.ai.router import ProviderConfig, ProviderRouter


class _FakeStore:
    backend = "sqlite"

    def __init__(self, count: int | None) -> None:
        self._count = count

    async def count_companies(self) -> int:
        if self._count is None:
            raise RuntimeError("mongodb://user:hunter2@db.internal refused")
        return self._count


@pytest.fixture
def two_providers(monkeypatch):
    chain = ProviderRouter([
        ProviderConfig("doc-a", "openai-compatible", "https://a.example", api_key="sk-a", priority=1),
        ProviderConfig("doc-b", "openai-compatible", "https://b.example", api_key="sk-b", priority=2),
    ])

    async def on_cooldown(provider_id: str) -> bool:
        return provider_id == "doc-b"

    monkeypatch.setattr(ProviderRouter, "from_env", classmethod(lambda cls: chain))
    monkeypatch.setattr(ai_router, "is_provider_on_cooldown", on_cooldown)


async def test_deep_scan_reports_provider_chain_and_company_graph(monkeypatch, two_providers):
    monkeypatch.setattr(graph_store, "_graph_store", _FakeStore(3))
    # Keep the scan hermetic: these two would open real connections.
    monkeypatch.setattr(diagnostics, "_check_ollama", lambda base: {"reachable": False})
    monkeypatch.setattr(diagnostics, "_check_github_readiness", lambda: {"status": "no_token"})

    deep = await diagnostics.run_deep_diagnostics()

    assert deep["provider_chain"] == {
        "provider_count": 2,
        "active_count": 1,
        "providers": [
            {"id": "doc-a", "type": "openai-compatible", "priority": 1, "on_cooldown": False},
            {"id": "doc-b", "type": "openai-compatible", "priority": 2, "on_cooldown": True},
        ],
    }
    assert deep["company_graph"] == {
        "store_connected": True,
        "companies_count": 3,
        "store_backend": "sqlite",
    }


async def test_company_graph_failure_is_reported_without_detail(monkeypatch):
    monkeypatch.setattr(graph_store, "_graph_store", _FakeStore(None))
    assert await diagnostics._check_company_graph() == {
        "store_connected": False,
        "error": "company graph store unreachable",
    }
