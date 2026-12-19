# Runbook: running the agency on local models

1. Install Ollama (or LM Studio, vLLM, LocalAI) on the machine that runs the agency.
   Pull a model yourself; the agency never downloads one:
   ```bash
   ollama pull qwen3.6:35b-a3b     # ~23 GB, tools + thinking, needs ~32 GB free
   ollama pull qwen2.5-coder:7b    # ~5 GB, tools
   ollama pull qwen3-coder:30b     # ~19 GB, tools; listed in the gateway's model registry
   ```
   `ProviderRouter` can use any installed model. The gateway (`LLM_ROUTER_ENABLED`) only
   routes to models listed in `config/llm/models.yaml`, which ships `qwen3-coder:30b` and
   `deepseek-r1:32b` for Ollama: pull one of those, or add an entry for your model there
   (`provider: ollama`, a `priority`, and its capabilities) before expecting gateway chat
   to pick it.
2. Point the agency at it: `OLLAMA_BASE=http://127.0.0.1:11434` (use `127.0.0.1`, not
   `localhost`, on Windows: Ollama listens on IPv4 only). For the gateway, set
   `OLLAMA_ENABLED=true` (or `LMSTUDIO_ENABLED`, `VLLM_ENABLED`, `LOCALAI_ENABLED`).
3. For full privacy set `PROVIDER_PRIVACY_MODE=local_only` (the default,
   `local_first_free_cloud`, falls back to free cloud tiers): prompts go only to local
   endpoints. "Local" is decided by the host: loopback, private (RFC 1918) and link-local
   addresses, single-label container names and `.local`/`.internal`/`.lan` names. A model
   server elsewhere on your private network therefore counts as local; a tunnel does not.
   The check reads the host name as written and does not resolve it: a name such as
   `gpu-box.local` or `ollama` is trusted to point inside your network. Use names your
   own DNS or container network controls (or an IP address); a name that resolves to a
   public address would be treated as local. A bare number such as `134744072` is
   refused, since resolvers read it as an IPv4 address.
4. Check: Providers → Brain tab → "Where model calls may go" → Local models, or
   `GET /api/providers/local-status`. It lists reachable endpoints, installed and loaded
   models with capabilities and context length, and the model each role should use. A
   role with no fitting model shows a `ollama pull ...` suggestion; nothing runs it.
5. Optional: "Load" (`POST /api/providers/local-warm`) loads an installed model ahead of
   the first request. Only for a loopback endpoint (this machine), and refused when it
   would not fit in free memory.
6. Concurrency: `LOCAL_MODEL_MAX_CONCURRENCY` (default 2) requests per local endpoint
   for calls through `ProviderRouter` (`packages/ai/router.py`); the rest wait. It is live:
   a changed value applies to new requests. Raise it for vLLM, keep it low for a single
   consumer GPU. The gateway (`packages/llm`, `LLM_ROUTER_ENABLED`) has its own,
   separate per-provider limit, `max_concurrency` in `config/llm/providers.yaml`.

Failure classes in the status: `unreachable` (not running / wrong port), `timeout`
(busy or loading), `unauthorized` (a key is required), `not_found` (wrong path or no base
URL), `http_error`, `bad_response`.

A home PC reached through ngrok or Cloudflare is not local: in `local_only` it is refused.
Run the agency on that PC, or choose `local_first_free_cloud` knowingly.
