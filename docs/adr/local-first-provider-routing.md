# ADR: Local-first provider routing with explicit privacy modes

**Status:** Accepted
**Date:** 2026-12-14

## Context

Model calls went to whatever provider the failover chain reached, and "free" was decided
by provider name (`provider_access_tier`, whose fallback for an unknown provider was
`windows_server`, unsafe as a privacy decision). Paid use was gated by `ALLOW_PAID_BRAIN`
and the stored provider policy only. Free tiers differ: some log or train on prompts, some
are expiring credits that need a card. A home PC reached through a tunnel is not local.

## Decision

1. One setting, `PROVIDER_PRIVACY_MODE` (Platform control, live): `local_only`,
   `local_first_free_cloud` (default since 2026-12-19, see below), `explicit_paid`.
   Unknown value → `local_only` (fail closed).
2. Billing class per provider in `config/llm/billing.yaml` (`local_free`, `cloud_free_tier`,
   `promotional_credit`, `paid`, `unknown_billing`), each with `verified_on` and a source.
   An unreadable file yields no rows, so every remote provider becomes `unknown_billing`
   and is refused outside `explicit_paid`.
3. Locality from the endpoint host only (`inference_policy.is_local_host`).
4. Enforced at both choke points: `ProviderRouter._chat_completion` (filter before any
   request; nothing allowed → `InferencePolicyBlockedError`) and the gateway's candidate
   builder (`packages/llm/router.py`). `explicit_paid` still needs `ALLOW_PAID_BRAIN` / the
   stored policy for paid providers: the mode widens nothing on its own.
5. Local endpoints get a per-endpoint concurrency bound (`LOCAL_MODEL_MAX_CONCURRENCY`).
6. CI (`.github/scripts/provider_policy.py`, `ci-failure-autofix.yml`) needs
   `explicit_paid` as well as `allow_paid` before a paid call.
7. When no provider is allowed, durable work waits (`RetryLater` → `retrying` with bounded
   backoff) instead of failing or escalating to a paid provider.

## Consequences

- A cloud deploy with no local model must set `local_first_free_cloud`, or every model call
  there is refused. This is the main rollout risk; it is called out in the changelog.
- Billing facts age. The file records when each was checked; re-verify before relying on it.
- Local model discovery and recommendations (`packages/ai/local_inference.py`) never
  download or load a model on their own; loading is an operator action with a memory check.

## Amendment (2026-12-19): default is `local_first_free_cloud`

The `local_only` default refused every model call on the hosted backend, which has no
local model and reaches the operator's PC only through a tunnel (not local by rule 3).
The agency stopped completing tasks the moment the change deployed. The default is now
`local_first_free_cloud`: local endpoints first, then `cloud_free_tier` providers, never
paid or `unknown_billing`. `local_only` remains one click away for a private install, and
an unknown value still fails closed to `local_only`.
