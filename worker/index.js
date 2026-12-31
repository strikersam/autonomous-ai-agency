/**
 * Cloudflare Worker entry for the production app.
 *
 * Serves the built React SPA (frontend/build, bound as ASSETS) and reverse-proxies
 * every /api/* request to the Render backend. Proxying keeps the app and API on the
 * SAME origin, so there are no CORS requirements and the Authorization: Bearer token
 * (stored client-side and sent by frontend/src/api.js) passes straight through.
 *
 * Non-/api paths fall through to static assets; SPA client-side routes are handled by
 * the `not_found_handling: "single-page-application"` setting in wrangler.jsonc.
 *
 * CRITICAL: API responses MUST NOT be cached by Cloudflare's CDN. The SPA's
 * `not_found_handling: "single-page-application"` setting serves index.html for
 * any unmatched path — including /api/* paths if the worker somehow doesn't run
 * first. If Cloudflare caches that HTML response at an /api/* URL, every subsequent
 * browser request to that API endpoint gets the cached HTML instead of the real
 * API response (307 redirect, 401 JSON, etc.). This was the root cause of the
 * "social login button click does nothing" bug: /api/auth/github/login was cached
 * as SPA HTML, so clicking the button navigated to the cached HTML page instead
 * of following the 307 redirect to GitHub. Fix: set `Cache-Control: no-store` on
 * every proxied API response so the CDN never caches it.
 */
export { Watchdog } from "./watchdog.js";

// Backend moved from Render (512 MB cap, repeated restarts) to Altare, Dec 2026.
// Render is retired, so there is no Render host to roll back to.
const BACKEND_ORIGIN = "https://autonomous-ai-agency.go.altare.global";

// Backend path prefixes to reverse-proxy to Render. Everything else is the SPA.
// Keep this in sync with assets.run_worker_first in wrangler.jsonc.
// Keep in sync with assets.run_worker_first in wrangler.jsonc.
// "/admin/api" is proxied (not "/admin") so admin-gated JSON endpoints like
// /admin/api/policy/brain reach the Render backend (the Brain card needs this),
// while the "/admin" HTML portal path is left to normal asset/SPA handling.
const PROXY_PREFIXES = ["/api", "/v1", "/v4", "/runtimes", "/admin/api", "/agent"];

const LANDING_ALIASES = ["/home", "/home/", "/home.html"];

function needsProxy(pathname) {
  return PROXY_PREFIXES.some((p) => pathname === p || pathname.startsWith(p + "/"));
}

const CSP_LANDING = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; " +
  "font-src https://fonts.gstatic.com; img-src 'self' data:; base-uri 'self'; form-action 'self'; frame-ancestors 'none'";

// Security headers for everything the Worker serves itself (API responses come from the
// backend, which sets its own). Rebuilds the Response because asset and redirect
// responses have immutable headers. The CSP is only for the static landing page: the
// app shell needs a wider policy and would break under this one.
function withSecurityHeaders(response, url, landing = false) {
  const headers = new Headers(response.headers);
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("X-Frame-Options", "DENY");
  headers.set("Referrer-Policy", "strict-origin-when-cross-origin");
  if (url.protocol === "https:") headers.set("Strict-Transport-Security", "max-age=31536000");
  if (landing) headers.set("Content-Security-Policy", CSP_LANDING);
  return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
}

async function handle(request, env) {
    const url = new URL(request.url);

    if (needsProxy(url.pathname)) {
      const target = BACKEND_ORIGIN + url.pathname + url.search;
      const proxied = new Request(target, request);
      proxied.headers.set("X-Forwarded-Host", url.host);
      const response = await fetch(proxied, { redirect: "manual" });
      // CRITICAL: Prevent Cloudflare's CDN from caching API responses.
      const headers = new Headers(response.headers);
      headers.set("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0");
      headers.set("Pragma", "no-cache");
      headers.set("Expires", "0");
      return new Response(response.body, {
        status: response.status,
        statusText: response.statusText,
        headers,
      });
    }

    // The landing page has one canonical URL, "/". Every alias of the asset
    // (/home, /home/, /home.html) is a permanent redirect so crawlers never see
    // a duplicate that canonicalises elsewhere.
    if (LANDING_ALIASES.includes(url.pathname) && (request.method === "GET" || request.method === "HEAD")) {
      return withSecurityHeaders(Response.redirect(new URL("/" + url.search, url.origin).toString(), 301), url);
    }

    // "/" is the public landing page (frontend/public/home.html): static HTML that
    // crawlers can read without running the SPA. Every other path stays the SPA.
    // If the landing asset is ever missing, fall through to the SPA as before.
    if (url.pathname === "/" && (request.method === "GET" || request.method === "HEAD")) {
      const landing = await env.ASSETS.fetch(new Request(new URL("/home", url.origin), request));
      if (landing.status === 200) {
        return withSecurityHeaders(landing, url, true);
      }
    }

    // For non-API paths, try to serve a static asset first.
    const assetResponse = await env.ASSETS.fetch(request);
    // If the asset exists (200), serve it. If not (404), serve index.html
    // for SPA client-side routing — BUT only for non-API paths (API paths
    // are handled by needsProxy above and should NEVER reach here).
    if (assetResponse.status === 200) {
      return withSecurityHeaders(assetResponse, url);
    }
    // Pass asset redirects (e.g. a trailing-slash 307/308) through. Treating them
    // as "not found" served the noindex app shell, with no H1 and no links, at
    // URLs that should have redirected to a real page.
    if (assetResponse.status >= 300 && assetResponse.status < 400) {
      return withSecurityHeaders(assetResponse, url);
    }
    // A missing file (/favicon.ico, /old.png) is a real 404, not the app shell:
    // client-side routes never contain a file extension, and a 200 here is a soft-404.
    if (/\.[A-Za-z0-9]{1,8}$/.test(url.pathname)) {
      return withSecurityHeaders(new Response("Not found", { status: 404, headers: { "Content-Type": "text/plain; charset=utf-8" } }), url);
    }
    // SPA fallback: serve index.html for client-side routes like /login,
    // /dashboard, etc. This replaces the "single-page-application"
    // not_found_handling setting (which was causing the CDN to cache
    // index.html at /api/* URLs for navigation requests).
    const indexRequest = new Request(new URL("/", url.origin), request);
    const indexResponse = await env.ASSETS.fetch(indexRequest);
    // Clone + set no-cache so the SPA shell itself isn't cached at
    // random paths (only at "/" where it belongs).
    const spaHeaders = new Headers(indexResponse.headers);
    spaHeaders.set("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0");
    return withSecurityHeaders(new Response(indexResponse.body, {
      status: 200,
      statusText: "OK",
      headers: spaHeaders,
    }), url);
}

// True when `hour` (0-23, UTC) falls inside [start, end), wrapping midnight.
export function isQuietHour(hour, env) {
  const start = Number.parseInt((env && env.KEEPALIVE_QUIET_START_UTC) ?? "22", 10);
  const end = Number.parseInt((env && env.KEEPALIVE_QUIET_END_UTC) ?? "6", 10);
  if (!Number.isInteger(start) || !Number.isInteger(end) || start === end) return false;
  return start < end ? hour >= start && hour < end : hour >= start || hour < end;
}

export default {
  fetch: handle,

  async scheduled(event, env, ctx) {
    // Before the quiet hours check: a stopped backend must also come back at night.
    if (env.WATCHDOG) {
      ctx.waitUntil(
        env.WATCHDOG.get(env.WATCHDOG.idFromName("backend")).fetch("https://watchdog/check")
          .catch(e => console.error("watchdog error", e))
      );
    }

    // QUIET HOURS: stay silent so the free Render instance can sleep. Render
    // bills free instance hours while awake (750 h/month shared by all free
    // services) and one always-on service already uses 720-744 h. Defaults to
    // 22:00-05:59 UTC; set KEEPALIVE_QUIET_START_UTC equal to
    // KEEPALIVE_QUIET_END_UTC to disable and keep the service awake 24x7.
    if (isQuietHour(new Date(event.scheduledTime || Date.now()).getUTCHours(), env)) {
      console.log("quiet hours: skipping keep-warm and scheduler tick");
      return;
    }

    // Cloudflare Cron fires every minute. Two pings run in PARALLEL:
    //
    //   1. GET /api/ping  — unauthenticated, no DB I/O. The PRIMARY keep-warm
    //      signal: works even if CRON_SECRET is mismatched between Render env
    //      and the Cloudflare Worker secret (a 403 on the POST below would
    //      otherwise silently defeat Layer-A keep-warm and let Render sleep).
    //      This is the fix for the "everything is very slow" regression after
    //      PR #919 — that revert removed the parallel /api/health ping, leaving
    //      only the secret-gated POST, so any CRON_SECRET drift made Render
    //      sleep after 15 min idle.
    //
    //   2. POST /api/scheduler/tick — secret-gated, fires overdue APScheduler
    //      jobs + runs schedule cleanup. Best-effort: a 403 here is logged but
    //      does NOT stop the GET /api/ping keep-warm above.
    const secret = env.CRON_SECRET || "";

    // Primary keep-warm — always runs, always unauthenticated.
    ctx.waitUntil(
      fetch(BACKEND_ORIGIN + "/api/ping", { method: "GET" })
        .then(r => r.ok ? console.log("ping ok") : console.warn("ping", r.status))
        .catch(e => console.error("ping error", e))
    );

    // Secondary: scheduler tick (best-effort, secret-gated).
    ctx.waitUntil(
      fetch(BACKEND_ORIGIN + "/api/scheduler/tick", {
        method: "POST",
        headers: { "x-cron-secret": secret },
      })
        .then(r => r.ok ? console.log("tick ok") : console.warn("tick", r.status))
        .catch(e => console.error("tick error", e))
    );
  },
};
