"""Company schedules follow a changed cadence, and the 30-minute ones are slower.

At every 30 minutes, two company schedules kept one self-hosted brain far
behind: 74 tasks were created in a day and 1 finished (2026-12-14). Changing
the cron in code also never reached a running deploy, because activation only
replaced a job whose instruction text had changed.
"""
from __future__ import annotations

from types import SimpleNamespace

from services import company_agency as ca


def test_no_company_schedule_runs_every_30_minutes():
    by_suffix = {d["name_suffix"]: d["cron"] for d in ca.COMPANY_SCHEDULES}
    assert by_suffix["website-health-scan"] == "0 */4 * * *"
    assert by_suffix["company-graph-sync"] == "0 */4 * * *"
    assert not any(c.startswith("*/30") for c in by_suffix.values())


async def test_activation_replaces_a_job_whose_cadence_changed(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("AGENCY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENCY_SQLITE_DB_PATH", str(tmp_path / "agency.db"))
    from models.company_graph import Company
    from packages.scheduler.scheduler import AgentScheduler

    sched = AgentScheduler()
    svc = ca.CompanyAgencyService()
    svc._scheduler = sched
    company = Company(id="co_cad", name="Cadence Co", domain="cadence.test", owner_id="t",
                      onboarding_status="complete")
    analyst = SimpleNamespace(id="sp1", family="analytics", is_provisioned=True,
                              status="active", name="Analyst", model_copy=lambda update: analyst)

    class _Store:
        async def get_company(self, cid):
            return company

        async def list_specialists(self, cid):
            return [analyst]

        async def update_specialist(self, s):
            return s

    import services.company_graph_store as cgs
    monkeypatch.setattr(cgs, "get_company_graph_store", lambda: _Store())
    old = [dict(d, cron="*/30 * * * *") if d["name_suffix"] == "website-health-scan" else d
           for d in ca.COMPANY_SCHEDULES]
    new = list(ca.COMPANY_SCHEDULES)

    def _scan_jobs():
        return [j for j in sched.list()
                if "company:co_cad" in (j.tags or []) and "website-health-scan" in (j.tags or [])]

    try:
        monkeypatch.setattr(ca, "COMPANY_SCHEDULES", old)
        await svc.activate_company("co_cad", start_runtimes=False, create_schedules=True)
        assert [j.cron for j in _scan_jobs()] == ["*/30 * * * *"]
        total = len([j for j in sched.list() if "company:co_cad" in (j.tags or [])])

        monkeypatch.setattr(ca, "COMPANY_SCHEDULES", new)
        await svc.activate_company("co_cad", start_runtimes=False, create_schedules=True)
        assert [j.cron for j in _scan_jobs()] == ["0 */4 * * *"]
        assert len([j for j in sched.list() if "company:co_cad" in (j.tags or [])]) == total
    finally:
        sched.shutdown()


async def test_a_paused_schedule_stays_paused_when_its_text_changes(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("AGENCY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENCY_SQLITE_DB_PATH", str(tmp_path / "agency.db"))
    from models.company_graph import Company
    from packages.scheduler.scheduler import AgentScheduler

    sched = AgentScheduler()
    svc = ca.CompanyAgencyService()
    svc._scheduler = sched
    company = Company(id="co_paused", name="Paused Co", domain="paused.test", owner_id="t",
                      onboarding_status="complete")
    analyst = SimpleNamespace(id="sp1", family="analytics", is_provisioned=True,
                              status="active", name="Analyst", model_copy=lambda update: analyst)

    class _Store:
        async def get_company(self, cid):
            return company

        async def list_specialists(self, cid):
            return [analyst]

        async def update_specialist(self, s):
            return s

    import services.company_graph_store as cgs
    monkeypatch.setattr(cgs, "get_company_graph_store", lambda: _Store())
    old = [dict(d, instruction="old text") if d["name_suffix"] == "website-health-scan" else d
           for d in ca.COMPANY_SCHEDULES]
    new = list(ca.COMPANY_SCHEDULES)

    def _scan_jobs():
        return [j for j in sched.list()
                if "company:co_paused" in (j.tags or []) and "website-health-scan" in (j.tags or [])]

    try:
        monkeypatch.setattr(ca, "COMPANY_SCHEDULES", old)
        await svc.activate_company("co_paused", start_runtimes=False, create_schedules=True)
        assert "old text" in _scan_jobs()[0].instruction
        sched.toggle(_scan_jobs()[0].job_id, enabled=False)
        others = [j.enabled for j in sched.list() if j not in _scan_jobs()]

        monkeypatch.setattr(ca, "COMPANY_SCHEDULES", new)
        status = await svc.activate_company("co_paused", start_runtimes=False, create_schedules=True)
        assert [("old text" in j.instruction, j.enabled) for j in _scan_jobs()] == [(False, False)]
        assert [j.enabled for j in sched.list() if j not in _scan_jobs()] == others and all(others)
        assert [s["status"] for s in status["schedules_created"] if "website-health-scan" in s["name"]] == ["paused"]
    finally:
        sched.shutdown()
