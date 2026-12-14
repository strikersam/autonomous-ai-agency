# Runbook: provider failover and waiting

Order of preference for every model call (`docs/adr/local-first-provider-routing.md`):

1. local endpoints (by host), in router order;
2. other local endpoints;
3. free cloud tiers, only in `local_first_free_cloud` (`config/llm/billing.yaml`, class
   `cloud_free_tier`);
4. paid providers, only in `explicit_paid` **and** with paid access allowed;
5. otherwise: nothing is called. Interactive calls fail with `InferencePolicyBlockedError`
   (it names the mode and the refused providers); durable compositions wait in `retrying`
   (`waiting_for_provider`) with backoff up to 15 minutes, holding no worker.

Within the allowed set the existing failover rules hold: `429` → next provider with
backoff, `410` → that model is marked dead and the next model on the same provider is
tried (the long provider cooldown applies only when the provider has no live model left),
`419` → skip that model only (in the gateway router, `packages/llm/router.py`; the legacy
`call_llm` path treats `419` like `429` and moves to the next provider), an
ngrok "endpoint offline" reply → short cooldown, model not marked dead.

| Symptom | Cause | Fix |
|---|---|---|
| Every call refused on the cloud deploy | `local_only` and no local model there | set `PROVIDER_PRIVACY_MODE=local_first_free_cloud` (Platform controls) |
| Cerebras / Together never used | not `cloud_free_tier` | intended; `explicit_paid` enables them |
| CI autofix skips paid models | CI needs `explicit_paid` + allow paid | set the repo variable if intended |
| Local model slow under load | concurrency bound | `LOCAL_MODEL_MAX_CONCURRENCY` for `ProviderRouter` calls; for the gateway (`LLM_ROUTER_ENABLED`), `max_concurrency` in `config/llm/providers.yaml` |
| Billing class wrong | the provider changed its terms | edit `config/llm/billing.yaml` with a new `verified_on` and source |
