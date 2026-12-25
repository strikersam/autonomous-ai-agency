"""
services/company_agency.py — Company Agency Orchestration Service

After onboarding completes, this service:
1. Assigns the optimal runtime to each provisioned specialist
2. Starts all needed agent runtimes (Hermes, OpenCode, Goose, Aider, Claude Code, etc.)
3. Creates 24x7 recurring schedules: website scan, security audit, stack monitor, etc.
4. Manages the full lifecycle: activate → run 24x7 → deactivate

Architecture:
  Onboarding complete → CompanyAgencyService.activate_company()
    ├── Assign runtimes to specialists (family → optimal runtime mapping)
    ├── Start runtime containers/processes via runtimes/control.py
    ├── Create 24x7 schedules via agent/scheduler.py
    │   ├── Website health scan (every 30 min)
    │   ├── Security audit (daily)
    │   ├── Stack change detection (daily)
    │   ├── Code quality scan (daily)
    │   ├── Trend watch (every 6 hours)
    │   └── Company graph sync (every 30 min)
    └── Track agency status persistently

Usage:
    from services.company_agency import get_company_agency_service

    service = get_company_agency_service()
    status = await service.activate_company("company_123")
    health = await service.get_company_agency_health("company_123")
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime
from typing import Any

from models.company_graph import SpecialistFamily

log = logging.getLogger("company_graph.agency")

# ── Specialist Family → Optimal Runtime Mapping ──────────────────────────────
# Each specialist family has a preferred runtime based on capability match.
# Ordered by preference: first available runtime wins.
# "internal_agent" is always the final fallback (always available).

FAMILY_RUNTIME_MAP: dict[SpecialistFamily, list[str]] = {
    # Frontend specialist → Goose (web automation, browser testing)
    "frontend":      ["goose", "opencode", "aider", "internal_agent"],
    # Backend specialist → OpenCode (code generation, API work)
    "backend":       ["opencode", "claude_code", "hermes", "internal_agent"],
    # Fullstack specialist → Claude Code (complex multi-file work)
    "fullstack":     ["claude_code", "opencode", "goose", "internal_agent"],
    # Engineering specialist → Claude Code (complex engineering tasks)
    "engineering":   ["claude_code", "opencode", "aider", "internal_agent"],
    # Security specialist → Claude Code (deep security review)
    "security":      ["claude_code", "internal_agent"],
    # DevOps specialist → Aider (pair programming for infra)
    "devops":        ["aider", "hermes", "internal_agent"],
    # QA specialist → OpenCode (test generation) or InternalAgent (quick tests)
    "qa":            ["opencode", "internal_agent"],
    # Docs specialist → Goose (CLI automation for docs)
    "docs":          ["goose", "opencode", "internal_agent"],
    # Analytics specialist → Hermes (data processing)
    "analytics":     ["hermes", "internal_agent"],
    # Data specialist → Hermes (data pipelines)
    "data":          ["hermes", "internal_agent"],
    # ML specialist → Claude Code (complex ML engineering)
    "ml":            ["claude_code", "hermes", "internal_agent"],
    # Cloud specialist → Aider (infra and cloud ops)
    "cloud":         ["aider", "hermes", "internal_agent"],
    # Infra specialist → Aider (infrastructure)
    "infra":         ["aider", "hermes", "internal_agent"],
    # Architecture specialist → Claude Code (system design)
    "architecture":  ["claude_code", "opencode", "internal_agent"],
    # Product specialist → Goose (CLI/product management)
    "product":       ["goose", "internal_agent"],
    # Design specialist → Goose (web/UI tasks)
    "design":        ["goose", "internal_agent"],
    # UX specialist → Goose (web/UI tasks)
    "ux":            ["goose", "internal_agent"],
    # Mobile specialist → OpenCode (code generation)
    "mobile":        ["opencode", "claude_code", "internal_agent"],
    # E-commerce specialist → OpenCode
    "ecommerce":     ["opencode", "claude_code", "internal_agent"],
    # Operations specialist → Goose (CLI automation)
    "operations":    ["goose", "internal_agent"],
    # Agile specialist → InternalAgent (lightweight coordination)
    "agile":         ["internal_agent"],
    # Portfolio specialist → InternalAgent
    "portfolio":     ["internal_agent"],
    # Delivery Manager → InternalAgent (lightweight coordination)
    "delivery":      ["internal_agent"],
    # ── Business / domain specialists ──
    # SEO / content / marketing → Goose (web research + CLI), then internal.
    "seo":           ["goose", "hermes", "internal_agent"],
    "content":       ["goose", "opencode", "internal_agent"],
    "marketing":     ["goose", "hermes", "internal_agent"],
    # Commerce ops — catalog/order/asset specialists lean on data + code runtimes.
    "merchandising": ["hermes", "opencode", "internal_agent"],
    "pim":           ["hermes", "opencode", "internal_agent"],
    "oms":           ["opencode", "hermes", "internal_agent"],
    "dam":           ["goose", "hermes", "internal_agent"],
    # CRM / support — lightweight coordination + CLI automation.
    "crm":           ["hermes", "goose", "internal_agent"],
    "support":       ["goose", "internal_agent"],
    # Trading / research — data-heavy, reasoning-first.
    "trading":       ["hermes", "claude_code", "internal_agent"],
    "research":      ["claude_code", "hermes", "internal_agent"],
    # Platform operations — infra-style tooling.
    "platform":      ["aider", "hermes", "internal_agent"],
}

# ── 24x7 Schedule Definitions ────────────────────────────────────────────────
# Each schedule dispatches tasks to the appropriate specialist + runtime.
# Cron format: minute hour day-of-month month day-of-week

COMPANY_SCHEDULES = [
    {
        "name_suffix": "website-health-scan",
        "reports_only": True,
        # Every 4 hours: at every 30 minutes one self-hosted brain fell behind
        # (74 tasks created in a day, 1 finished; 2026-12-14).
        "cron": "0 */4 * * *",
        "instruction": (
            "Run a health scan on all registered websites for this company.\n\n"
            "Steps:\n"
            "1. Fetch each website URL, record HTTP status, TLS expiry, and response time.\n"
            "2. Compare detected tech stack against the Company Graph's last recorded stack.\n"
            "3. Flag any: HTTP non-200, TLS expiring <30 days, load time >3s, new systems detected.\n"
            "4. If ANY degradation found: create a GitHub issue with severity (P1=down, P2=degraded, P3=change).\n"
            "5. Update Company Graph via PATCH /api/company/{company_id} with findings.\n\n"
            "Signal-driven: only create issues when state changes from last scan — "
            "do not create duplicate issues for ongoing outages."
        ),
        "specialist_family": "frontend",
        "priority": 4,
    },
    {
        "name_suffix": "seo-geo-aeo-aio-audit",
        "cron": "0 4 * * *",                   # Daily at 4 AM UTC
        "instruction": (
            "Audit and fix how the company's public website ranks in search and is "
            "read, quoted and cited by AI systems.\n\n"
            "Steps:\n"
            "1. Run POST /api/company/{company_id}/seo/audit on the company domain. It "
            "covers SEO (titles, descriptions, canonicals, links, speed), GEO (robots.txt, "
            "AI crawlers allowed, sitemap.xml, llms.txt, semantic landmarks), AEO "
            "(answer-first passages, FAQ/Question content marked up) and AIO "
            "(valid JSON-LD: Organization, WebSite, WebPage, BreadcrumbList, FAQPage).\n"
            "2. Compare with the previous audit (GET /api/company/{company_id}/seo/audits); "
            "act only on findings that are new or still open.\n"
            "3. If the company has a connected repo, fix the findings in code: the "
            "mechanical ones with services/seo_fixer.py (it writes robots.txt, "
            "sitemap.xml and llms.txt to the served web root, e.g. frontend/public/), "
            "the rest by hand. Open one pull request with the fixes and the audit "
            "scores before and after; never push to the default branch.\n"
            "4. Without a repo, delegate the findings (POST "
            "/api/company/{company_id}/seo/audits/{audit_id}/delegate).\n\n"
            "Signal-driven: no pull request or issue when nothing changed since the last run."
        ),
        "specialist_family": "seo",
        # Only for companies staffed with an SEO specialist.
        "requires_family": "seo",
        "priority": 3,
    },
    {
        "name_suffix": "security-audit",
        "reports_only": True,
        "cron": "0 9 * * *",                   # Daily at 9 AM UTC
        "instruction": (
            "Run a comprehensive security audit for this company.\n\n"
            "Steps:\n"
            "1. Check website security headers: CSP, HSTS, X-Frame-Options, X-Content-Type-Options.\n"
            "2. Look up CVEs for every detected system in the Company Graph "
            "(use pip-audit or PyPI Security Advisories for Python, npm audit for Node).\n"
            "3. Scan any linked repositories for committed secrets (gitleaks or truffleHog patterns).\n"
            "4. Check Python/Node dependency freshness against the repo's requirements.txt/package.json.\n\n"
            "Output:\n"
            "- Create GitHub issues for HIGH/CRITICAL findings with remediation steps.\n"
            "- For MEDIUM/LOW: add to a weekly digest comment on an existing 'security-audit' issue.\n"
            "- End the report with a security score from 0 to 100 and what lowered it.\n\n"
            "Only report NEW findings not already tracked in open GitHub issues."
        ),
        "specialist_family": "security",
        "priority": 2,
    },
    {
        "name_suffix": "stack-change-detection",
        "reports_only": True,
        "cron": "0 6 * * *",                   # Daily at 6 AM UTC
        "instruction": (
            "Re-scan all company websites and repositories for technology stack changes.\n\n"
            "Steps:\n"
            "1. Re-run the website scanner on all URLs in the Company Graph.\n"
            "2. Diff detected_systems against the stored Company Graph — find added/removed systems.\n"
            "3. For each ADDED system: assess impact (new CDN? new CMS? potential cost/security implication).\n"
            "4. For each REMOVED system: flag as possible migration or incident signal.\n"
            "5. Update the Company Graph with new detected_systems.\n"
            "6. Create a GitHub issue titled '[Stack Delta] {date}' summarising changes if any occurred.\n\n"
            "Do not create an issue if nothing changed — only signal on delta."
        ),
        "specialist_family": "backend",
        "priority": 5,
    },
    {
        "name_suffix": "code-quality-scan",
        "reports_only": True,
        "cron": "0 12 * * *",                  # Daily at 12 PM UTC
        "instruction": (
            "Run a code quality analysis across all company repositories.\n\n"
            "Steps:\n"
            "1. Run flake8/ruff (Python) or eslint (JS) on the repo — count violations by severity.\n"
            "2. Run pytest --cov if tests exist — record coverage percentage.\n"
            "3. Check for TODO/FIXME/HACK markers with count and trend vs last scan.\n"
            "4. Check that every public function has a type annotation (Python) or JSDoc (JS).\n"
            "5. Identify the single highest-value cleanup task (worst file, lowest coverage, etc.).\n\n"
            "Output:\n"
            "- Create a GitHub issue titled '[Quality] {date}' only if quality is declining.\n"
            "- If improving, comment on the existing quality issue with the metric update.\n"
            "- End the report with a quality score from 0.0 to 1.0 (coverage and lint pass rate)."
        ),
        "specialist_family": "engineering",
        "priority": 6,
    },
    {
        "name_suffix": "trend-watch",
        "reports_only": True,
        "cron": "0 */6 * * *",                 # Every 6 hours
        "instruction": (
            "Check for AI/tech trends that could create a competitive advantage for this company.\n\n"
            "Steps:\n"
            "1. Check for new Ollama model releases (GET https://ollama.com/library).\n"
            "2. Check for new Claude/OpenAI model announcements on their changelogs.\n"
            "3. Check HackerNews/GitHub trending for frameworks matching the company's detected tech stack.\n"
            "4. Check CVE feeds for vulnerabilities in the company's detected systems.\n\n"
            "Output rules:\n"
            "- Only create a GitHub issue if the trend is DIRECTLY actionable for this company's stack.\n"
            "- Issue title format: '[Trend] {category}: {title}' with recommendation and effort estimate.\n"
            "- Skip trends already tracked in open GitHub issues (check first).\n"
            "- New Ollama models: always actionable if better than current default model."
        ),
        "specialist_family": "analytics",
        "priority": 7,
    },
    {
        "name_suffix": "company-graph-sync",
        "reports_only": True,
        "cron": "0 */4 * * *",                 # Every 4 hours (see website-health-scan)
        "instruction": (
            "Sync the Company Graph and verify platform health.\n\n"
            "Steps:\n"
            "1. GET /api/company/{company_id} — verify the record exists and is not stale.\n"
            "2. GET /api/agents — verify each specialist is active and has recent activity.\n"
            "3. Check that scheduled tasks are executing: last_activity timestamp < 2× cron interval.\n"
            "4. GET /api/health — verify all backend services are UP.\n"
            "5. Update specialist statistics: success_count, error_count, last_activity.\n\n"
            "Alert: if any specialist has been inactive >2× its scheduled interval, "
            "create a P2 GitHub issue: '[Health] Specialist {name} stalled at {last_activity}'.\n"
            "Do not create duplicate alerts for already-open health issues."
        ),
        "specialist_family": "operations",
        "priority": 8,
    },
]

# ── Runtime IDs that map to runtimes/control.py ──────────────────────────────
# These are the container names used by docker compose and runtimes/control.py
RUNTIME_IDS: dict[str, str] = {
    "hermes":          "hermes",
    "opencode":        "opencode",
    "goose":           "goose",
    "aider":           "aider",
    "claude_code":     "claude_code",
    "jcode":           "jcode",
    "task_harness":    "task_harness",
    "internal_agent":  "internal_agent",
}


# Added to every schedule marked `reports_only`.
_REPORT_ONLY = (
    "This is a scan: change no files in the repository, commit nothing and open no pull request. "
    "The result is your report. If something needed for a step does not exist, say so in the "
    "report and go on; do not build it."
)


def schedule_instruction(company: Any, schedule_def: dict[str, Any]) -> str:
    """The instruction a company schedule runs: company context, its ranked
    priorities, then the task.

    Priorities captured at onboarding used to shape only the onboarding tasks;
    the 24x7 schedules never saw them. Every run now weighs its work by them.
    """
    lines = [
        f"Company: {company.name} (ID: {company.id})",
        f"Domain: {company.domain}",
    ]
    priorities = [p for p in (getattr(company, "priorities", None) or []) if str(p).strip()]
    if priorities:
        lines.append("Company priorities, most important first:")
        lines.extend(f"{i}. {p}" for i, p in enumerate(priorities, 1))
        lines.append("Put work that advances a higher-ranked priority first, and say "
                     "which priority each finding, issue or pull request serves.")
    lines.append(f"Task: {schedule_def['instruction']}")
    if schedule_def.get("reports_only"):
        lines.append(_REPORT_ONLY)
    return "\n".join(lines)


class CompanyAgencyService:
    """Orchestrates specialist activation, runtime startup, and 24x7 scheduling
    for a company after onboarding completes."""

    def __init__(self) -> None:
        self._agency_state: dict[str, dict[str, Any]] = {}

        # Lazy imports to avoid circular dependencies
        self._specialist_service = None
        self._onboarding_service = None
        self._scheduler = None

    # ── Properties (lazy) ────────────────────────────────────────────────────

    @property
    def specialist_service(self):
        if self._specialist_service is None:
            from services.specialist import get_specialist_service
            self._specialist_service = get_specialist_service()
        return self._specialist_service

    @property
    def scheduler(self):
        if self._scheduler is None:
            from packages.scheduler.scheduler import get_scheduler
            self._scheduler = get_scheduler()
        return self._scheduler

    # ── Runtime Resolution ───────────────────────────────────────────────────

    @staticmethod
    def resolve_runtime_for_family(
        family: SpecialistFamily,
    ) -> str:
        """Return the best available runtime for a specialist family.

        Checks available runtimes in preference order. Falls back to
        'internal_agent' which is always available.
        """
        preferences = FAMILY_RUNTIME_MAP.get(family, ["internal_agent"])
        return _pick_available_runtime(preferences)

    @staticmethod
    def get_runtime_preferences(
        family: SpecialistFamily,
    ) -> list[str]:
        """Return the ordered runtime preferences for a specialist family."""
        return list(FAMILY_RUNTIME_MAP.get(family, ["internal_agent"]))

    # ── Company Activation ───────────────────────────────────────────────────

    async def activate_company(
        self,
        company_id: str,
        start_runtimes: bool = True,
        create_schedules: bool = True,
    ) -> dict[str, Any]:
        """Activate a company's AI agency after onboarding completes.

        Steps:
        1. Assign optimal runtimes to all provisioned specialists
        2. Start the required runtime containers/processes
        3. Create 24x7 recurring schedules

        Args:
            company_id: The company to activate
            start_runtimes: Whether to start runtime containers
            create_schedules: Whether to create 24x7 schedules

        Returns:
            Dict with activation status, specialist assignments, and schedule IDs
        """
        log.info("CompanyAgency: activating company %s", company_id)

        from services.company_graph_store import get_company_graph_store
        store = get_company_graph_store()

        company = await store.get_company(company_id)
        if not company:
            return {
                "status": "error",
                "error": f"Company {company_id} not found",
            }

        result: dict[str, Any] = {
            "company_id": company_id,
            "company_name": company.name,
            "status": "activating",
            "activated_at": datetime.utcnow().isoformat(),
            "specialists": [],
            "runtimes_started": [],
            "runtime_errors": [],
            "schedules_created": [],
            "schedule_errors": [],
        }

        # ── Step 1: Assign runtimes to specialists ───────────────────────────
        specialists = await store.list_specialists(company_id)
        runtime_assignments: dict[str, str] = {}

        for specialist in specialists:
            if not specialist.is_provisioned:
                continue
            if specialist.status == "disabled":
                continue

            # Re-resolve runtime using the agency service's availability-aware
            # logic (not whatever was initially set during provisioning).
            best_runtime = self.resolve_runtime_for_family(specialist.family)
            runtime_assignments[specialist.id] = best_runtime

            # Update specialist with assigned runtime
            try:
                updated = specialist.model_copy(update={
                    "runtime": best_runtime,
                    "updated_at": datetime.utcnow(),
                })
                await store.update_specialist(updated)
                result["specialists"].append({
                    "id": specialist.id,
                    "name": specialist.name,
                    "family": specialist.family,
                    "runtime_assigned": best_runtime,
                    "status": specialist.status,
                })
                log.info(
                    "CompanyAgency: assigned %s → %s (family=%s)",
                    specialist.name, best_runtime, specialist.family,
                )
            except Exception as exc:
                # Warning, not error: the very next line falls back to
                # internal_agent, so the assignment still succeeds. Logging this
                # at ERROR reported a handled fallback as an incident and tripped
                # log_monitor's ERROR-triggered issue-filing.
                log.warning(
                    "CompanyAgency: runtime assignment for %s failed (%s) — "
                    "falling back to internal_agent",
                    specialist.id, exc,
                )
                runtime_assignments[specialist.id] = "internal_agent"

        # ── Step 2: Start required runtimes ──────────────────────────────────
        if start_runtimes:
            unique_runtimes = set(runtime_assignments.values())
            for runtime_id in unique_runtimes:
                if runtime_id == "internal_agent":
                    continue  # Always available, no need to start
                try:
                    start_result = await self._start_runtime(runtime_id)
                    if start_result.get("status") in ("started", "already_running",
                                                       "remote_managed"):
                        result["runtimes_started"].append({
                            "runtime_id": runtime_id,
                            "status": start_result.get("status"),
                            "details": start_result,
                        })
                    else:
                        result["runtime_errors"].append({
                            "runtime_id": runtime_id,
                            "error": start_result.get("error", "Unknown error"),
                        })
                except Exception as exc:
                    result["runtime_errors"].append({
                        "runtime_id": runtime_id,
                        "error": str(exc),
                    })
                    log.warning(
                        "CompanyAgency: failed to start runtime %s: %s",
                        runtime_id, exc,
                    )

        # ── Step 3: Create 24x7 schedules ────────────────────────────────────
        if create_schedules:
            staffed = {sp.family for sp in specialists
                       if sp.is_provisioned and sp.status != "disabled"}
            for schedule_def in COMPANY_SCHEDULES:
                required = schedule_def.get("requires_family")
                if required and required not in staffed:
                    continue
                try:
                    family = schedule_def["specialist_family"]
                    runtime_id = self.resolve_runtime_for_family(family)

                    # Use company name (not ID) so the schedule list is human-readable.
                    _co_label = (company.name or company_id).replace(" ", "-").lower()
                    schedule_name = f"company:{_co_label}:{schedule_def['name_suffix']}"

                    # Idempotency: this company's schedule for this suffix already
                    # exists → skip. Matched by the company tag, not the name: two
                    # companies with the same name share a name, and matching on
                    # it handed one company the other's jobs.
                    all_jobs = self.scheduler.list()
                    existing_jobs = [
                        j for j in all_jobs
                        if f"company:{company_id}" in (j.tags or [])
                        and schedule_def["name_suffix"] in (j.tags or [])
                    ]
                    if not existing_jobs and any(
                        j.name == schedule_name for j in all_jobs
                    ):
                        # Name taken by another company: keep ours distinct.
                        schedule_name = f"company:{_co_label}-{company_id[-6:]}:{schedule_def['name_suffix']}"
                    instruction = schedule_instruction(company, schedule_def)
                    # Someone paused it: the replacement must not start running again.
                    paused = bool(existing_jobs) and not any(j.enabled for j in existing_jobs)
                    if existing_jobs and (
                        existing_jobs[0].instruction != instruction
                        or existing_jobs[0].cron != schedule_def["cron"]
                    ):
                        # Priorities, the task text or the cadence changed: replace the job
                        # under its own name so runs use what the company wants now.
                        schedule_name = existing_jobs[0].name
                        for stale in existing_jobs:
                            self.scheduler.delete(stale.job_id)
                        existing_jobs = []
                    if existing_jobs:
                        existing_job = existing_jobs[0]
                        log.info(
                            "CompanyAgency: schedule '%s' already exists (job_id=%s), skipping creation",
                            schedule_name, existing_job.job_id,
                        )
                        result["schedules_created"].append({
                            "job_id": existing_job.job_id,
                            "name": schedule_name,
                            "cron": schedule_def["cron"],
                            "runtime": runtime_id,
                            # ScheduledJob has ``enabled`` (bool), not ``status`` —
                            # synthesise the active/paused label that the README
                            # and UI expect so this branch stops raising
                            # AttributeError and aborting every schedule after it.
                            "status": "active" if existing_job.enabled else "paused",
                            "note": "already_exists",
                        })
                        continue

                    job = self.scheduler.create(
                        name=schedule_name,
                        cron=schedule_def["cron"],
                        instruction=instruction,
                        description=f"[{schedule_def.get('name_suffix','agency')}] {schedule_def.get('instruction','')[:80]}",
                        runtime_id=runtime_id,
                        tags=[
                            "company-agency",
                            f"company:{company_id}",
                            f"specialist-family:{family}",
                            schedule_def["name_suffix"],
                            f"priority-{schedule_def['priority']}",
                            f"runtime-{runtime_id}",
                        ],
                    )
                    if paused:
                        job = self.scheduler.toggle(job.job_id, enabled=False)
                    result["schedules_created"].append({
                        "job_id": job.job_id,
                        "name": schedule_name,
                        "cron": schedule_def["cron"],
                        "runtime": runtime_id,
                        # ScheduledJob exposes ``enabled`` (bool) — derive the
                        # active/paused label that callers expect instead of
                        # touching a non-existent ``status`` attribute.
                        "status": "active" if job.enabled else "paused",
                    })
                    log.info(
                        "CompanyAgency: created schedule '%s' (cron=%s, runtime=%s)",
                        schedule_name, schedule_def["cron"], runtime_id,
                    )
                except Exception as exc:
                    result["schedule_errors"].append({
                        "schedule": schedule_def["name_suffix"],
                        "error": str(exc),
                    })
                    log.warning(
                        "CompanyAgency: failed to create schedule '%s': %s",
                        schedule_def["name_suffix"], exc,
                    )

        # ── Step 4: Register specialists as agents in AgentStore ────────────
        # The task execution pipeline (TaskExecutionCoordinator._resolve_agent)
        # only queries AgentStore — NOT CompanyGraphStore. Without this bridge,
        # provisioned specialists are orphaned records that the dispatcher
        # can never route work to. We create a public AgentDefinition for each
        # specialist so _select_agent() finds them.
        agents_registered = 0
        try:
            from agents.persona_library import persona_for_family
            from agents.store import AgentDefinition, get_agent_store
            agent_store = get_agent_store()
            for spec in specialists:
                if not spec.is_provisioned:
                    continue
                # The role persona (agency-agents, #1570) is the specialist's
                # system prompt; before it every specialist ran with none.
                # First load reads a file — keep it off the event loop (rule 25).
                persona = await asyncio.to_thread(
                    persona_for_family, spec.family, company.name or "",
                )
                # Idempotent: check if we already registered this specialist
                existing = await agent_store.get(
                    f"specialist:{spec.id}", owner_id=None,
                )
                if existing is not None:
                    # Backfill agents registered before personas existed, but
                    # never overwrite a prompt an operator has customised.
                    if persona and not existing.system_prompt:
                        existing.system_prompt = persona
                        await agent_store.update(existing)
                    agents_registered += 1
                    continue
                agent_def = AgentDefinition(
                    agent_id=f"specialist:{spec.id}",
                    owner_id=company_id,
                    name=f"[{company.name or company_id[:8]}] {spec.name}",
                    role=spec.family,
                    description=(
                        f"Auto-provisioned {spec.family} specialist for "
                        f"{company.name or company_id}"
                    ),
                    system_prompt=persona,
                    runtime_id=runtime_assignments.get(spec.id, spec.runtime or "internal_agent"),
                    task_types=spec.capabilities or [],
                    is_public=True,
                    cost_policy="allow_paid",  # Use the best available brain
                    tags=[
                        f"company:{company_id}",
                        f"specialist-family:{spec.family}",
                        "auto-provisioned",
                    ],
                )
                await agent_store.create(agent_def)
                agents_registered += 1
            log.info(
                "CompanyAgency: registered %d specialist agents in AgentStore for %s",
                agents_registered, company_id,
            )
        except Exception as exc:
            log.warning(
                "CompanyAgency: failed to register specialist agents for %s: %s",
                company_id, exc,
            )
        result["agents_registered"] = agents_registered

        # ── Final status ─────────────────────────────────────────────────────
        error_count = (
            len(result["runtime_errors"]) + len(result["schedule_errors"])
        )
        if error_count == 0:
            result["status"] = "active"
            log.info(
                "CompanyAgency: company %s fully activated — "
                "%d specialists, %d agents, %d runtimes, %d schedules",
                company_id,
                len(result["specialists"]),
                agents_registered,
                len(result["runtimes_started"]),
                len(result["schedules_created"]),
            )
        elif len(result["schedules_created"]) > 0:
            result["status"] = "degraded"
            result["degraded_reason"] = (
                f"{error_count} error(s) during activation — "
                "schedules created but some runtimes may be unavailable"
            )
        else:
            result["status"] = "failed"

        # Persist agency state
        self._agency_state[company_id] = result
        return result

    async def deactivate_company(
        self,
        company_id: str,
    ) -> dict[str, Any]:
        """Deactivate a company's AI agency.

        Stops all company-specific schedules and optionally stops runtimes.
        Does NOT delete specialists — they remain provisioned but idle.
        """
        log.info("CompanyAgency: deactivating company %s", company_id)

        result: dict[str, Any] = {
            "company_id": company_id,
            "status": "deactivating",
            "schedules_removed": 0,
            "errors": [],
        }

        # Remove all company schedules
        try:
            all_jobs = self.scheduler.list()
            company_jobs = [
                j for j in all_jobs
                if f"company:{company_id}" in (j.tags or [])
            ]
            for job in company_jobs:
                try:
                    self.scheduler.delete(job.job_id)
                    result["schedules_removed"] += 1
                except Exception as exc:
                    result["errors"].append(
                        f"Failed to delete schedule {job.job_id}: {exc}"
                    )
        except Exception as exc:
            result["errors"].append(f"Schedule cleanup error: {exc}")

        result["status"] = "inactive"
        self._agency_state.pop(company_id, None)
        log.info(
            "CompanyAgency: company %s deactivated — removed %d schedules",
            company_id, result["schedules_removed"],
        )
        return result

    async def get_company_agency_health(
        self,
        company_id: str,
    ) -> dict[str, Any]:
        """Get the current agency health status for a company."""
        from services.company_graph_store import get_company_graph_store
        store = get_company_graph_store()

        company = await store.get_company(company_id)
        if not company:
            return {"status": "error", "error": f"Company {company_id} not found"}

        # Get specialists with their runtime assignments
        specialists = await store.list_specialists(company_id)
        specialist_health = []
        for s in specialists:
            health = await self._check_runtime_health(s.runtime)
            specialist_health.append({
                "id": s.id,
                "name": s.name,
                "family": s.family,
                "runtime": s.runtime,
                "runtime_healthy": health.get("available", False),
                "runtime_error": health.get("error"),
                "status": s.status,
                "success_count": s.success_count,
                "error_count": s.error_count,
                "last_activity": s.last_activity.isoformat() if s.last_activity else None,
            })

        # Get company schedules
        company_schedules = []
        try:
            all_jobs = self.scheduler.list()
            company_schedules = [
                {
                    "job_id": j.job_id,
                    "name": j.name,
                    "cron": j.cron,
                    "enabled": j.enabled,
                    # ScheduledJob stores ``enabled`` (bool); the health payload
                    # is read by the dashboard which expects "active"/"paused".
                    "status": "active" if j.enabled else "paused",
                    "last_run": j.last_run.isoformat() if j.last_run else None,
                    "run_count": j.run_count,
                }
                for j in all_jobs
                if f"company:{company_id}" in (j.tags or [])
            ]
        except Exception as exc:
            log.warning("CompanyAgency: schedule health check failed: %s", exc)

        # Count runtimes and their health
        active_runtimes = set(
            s.runtime for s in specialists
            if s.runtime and s.is_provisioned
        )
        runtime_health = {}
        for rt in active_runtimes:
            health = await self._check_runtime_health(rt)
            runtime_health[rt] = health

        # Agency state
        agency = self._agency_state.get(company_id, {})
        active_schedules = sum(1 for s in company_schedules if s.get("enabled"))

        return {
            "company_id": company_id,
            "company_name": company.name,
            "agency_status": agency.get("status", "unknown"),
            "activated_at": agency.get("activated_at"),
            "specialists": {
                "total": len(specialist_health),
                "healthy": sum(1 for s in specialist_health if s["runtime_healthy"]),
                "unhealthy": sum(1 for s in specialist_health if not s["runtime_healthy"]),
                "details": specialist_health,
            },
            "runtimes": {
                "total": len(active_runtimes),
                "healthy": sum(1 for v in runtime_health.values() if v.get("available")),
                "unhealthy": sum(1 for v in runtime_health.values() if not v.get("available")),
                "details": runtime_health,
            },
            "schedules": {
                "total": len(company_schedules),
                "active": active_schedules,
                "details": company_schedules,
            },
            "is_healthy": (
                agency.get("status") == "active"
                and all(s["runtime_healthy"] for s in specialist_health)
                and active_schedules > 0
            ),
        }

    # ── Runtime Management Helpers ────────────────────────────────────────────

    async def _start_runtime(
        self,
        runtime_id: str,
    ) -> dict[str, Any]:
        """Start a runtime container or process.

        Delegates to runtimes/control.py for Docker/local subprocess management.
        """
        if runtime_id == "internal_agent":
            return {"status": "always_available", "message": "Internal agent is always available"}

        try:
            from runtimes.control import start_runtime as _start_rt
            return await _start_rt(runtime_id)
        except ImportError:
            return {
                "status": "unavailable",
                "error": "runtimes/control.py not importable",
            }
        except Exception as exc:
            return {
                "status": "error",
                "error": str(exc),
            }

    async def _check_runtime_health(
        self,
        runtime_id: str | None,
    ) -> dict[str, Any]:
        """Check if a runtime is healthy and available."""
        if not runtime_id or runtime_id == "internal_agent":
            return {"available": True, "message": "Always available"}

        try:
            from runtimes.manager import get_runtime_manager
            manager = get_runtime_manager()
            runtime = manager.get_runtime(runtime_id)
            if runtime is None:
                return {
                    "available": False,
                    "error": f"Runtime '{runtime_id}' not registered",
                }
            health = runtime.get("health", {})
            available = health.get("available", False) if isinstance(health, dict) else False
            return {
                "available": available,
                "latency_ms": health.get("latency_ms") if isinstance(health, dict) else None,
                "error": health.get("error") if isinstance(health, dict) else None,
            }
        except ImportError:
            return {"available": False, "error": "Runtime manager not available"}
        except Exception as exc:
            return {"available": False, "error": str(exc)}

    async def start_all_company_runtimes(
        self,
        company_id: str,
    ) -> dict[str, Any]:
        """Start all runtimes assigned to a company's specialists."""
        from services.company_graph_store import get_company_graph_store
        store = get_company_graph_store()

        specialists = await store.list_specialists(company_id)
        runtimes = set(
            s.runtime for s in specialists
            if s.runtime and s.runtime != "internal_agent" and s.is_provisioned
        )

        results = {}
        for rt in runtimes:
            results[rt] = await self._start_runtime(rt)

        return {
            "company_id": company_id,
            "runtimes": results,
            "started": sum(1 for v in results.values()
                          if v.get("status") in ("started", "already_running",
                                                  "remote_managed", "always_available")),
            "failed": sum(1 for v in results.values()
                         if v.get("status") not in ("started", "already_running",
                                                     "remote_managed", "always_available")),
        }


# ── Helpers ──────────────────────────────────────────────────────────────────

def _pick_available_runtime(preferences: list[str]) -> str:
    """Pick the first runtime from the preference list that is available.

    Checks:
    1. Runtime is registered in the RuntimeManager
    2. Runtime health check passes
    3. Falls back to 'internal_agent' if nothing available
    """
    for runtime_id in preferences:
        if runtime_id == "internal_agent":
            return "internal_agent"
        if _is_runtime_available_sync(runtime_id):
            return runtime_id
    return "internal_agent"


def _is_runtime_available_sync(runtime_id: str) -> bool:
    """Synchronous check if a runtime is available.

    Checks environment flags and registered adapter health.
    """
    # Check env flag (opt-in runtimes)
    env_flags = {
        "hermes":       "RUNTIME_HERMES_ENABLED",
        "opencode":     "RUNTIME_OPENCODE_ENABLED",
        "goose":        "RUNTIME_GOOSE_ENABLED",
        "aider":        "RUNTIME_AIDER_ENABLED",
        "claude_code":  "RUNTIME_CLAUDE_CODE_ENABLED",
        "jcode":        "RUNTIME_JCODE_ENABLED",
        "task_harness": "TASK_HARNESS_ENABLED",
    }
    flag = env_flags.get(runtime_id)
    if flag:
        raw = os.environ.get(flag, "").strip().lower()
        if raw and raw not in ("true", "1", "yes"):
            return False

    # Check if registered in RuntimeManager
    try:
        from runtimes.manager import get_runtime_manager
        manager = get_runtime_manager()
        runtime = manager.get_runtime(runtime_id)
        if runtime is None:
            return False
        health = runtime.get("health", {})
        return health.get("available", False) if isinstance(health, dict) else False
    except Exception:
        # If we can't check, assume it might be available
        return runtime_id in ("internal_agent",)


# ── Singleton ────────────────────────────────────────────────────────────────

_company_agency_service: CompanyAgencyService | None = None


def get_company_agency_service() -> CompanyAgencyService:
    """Get the singleton CompanyAgency service instance."""
    global _company_agency_service
    if _company_agency_service is None:
        _company_agency_service = CompanyAgencyService()
    return _company_agency_service


def set_company_agency_service(service: CompanyAgencyService) -> None:
    """Set the singleton CompanyAgency service instance (for testing)."""
    global _company_agency_service
    _company_agency_service = service
