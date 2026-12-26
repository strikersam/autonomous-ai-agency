"""agent/trend_watcher.py — Internet-connected AI trend intelligence.

Fetches from 13 public sources in parallel to discover:
  • arXiv research papers (LLM serving, inference, routing)
  • New Ollama model releases (GitHub)
  • Trending GGUF-compatible models on HuggingFace
  • Trending LLM-serving repos on GitHub
  • Reddit: r/LocalLLaMA, r/MachineLearning, r/artificial, r/tech, r/programming
  • Google News RSS: AI / LLM topics
  • Hacker News (Firebase topstories + Algolia fallback) — AI / LLM stories
  • Nvidia Developer Blog RSS (CUDA, TensorRT, GPU inference)
  • Papers With Code (trending ML methods/tasks)
  • AI newsletters: The Batch, Interconnects, The AI Edge, Simon Willison, Sebastian Raschka
  • Dev.to articles (top by tag: llm, AI, python, machinelearning, devops)
  • Lobsters (tech/programming community)
  • Product Hunt (AI product launches)

High-relevance findings (score >= 0.6) are registered as DetectedIssue items
in the improvement loop so the CEO + Dev agents can evaluate and act on them.
Very high-relevance findings (score >= 0.75) are auto-dispatched to Hermes Agent
for potential GitHub issue / PR creation.
All network calls are read-only, use only public / anonymous endpoints,
and require no API keys.
"""
from __future__ import annotations
# nosec: B603,B607,B413,B301,B104,B608

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET  # nosec B405
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import httpx

log = logging.getLogger("qwen-proxy")

# ── Domain relevance keywords ──────────────────────────────────────────────────
# Expanded to cover Nvidia / GPU acceleration, agents, RAG, fine-tuning, etc.
_KEYWORDS = frozenset({
    # Serving & proxy
    "ollama", "llm-server", "llm server", "local llm", "openai-compatible",
    "inference server", "model router", "llm proxy", "llm routing",
    # Formats & quantisation
    "gguf", "ggml", "quantization", "quantisation", "int4", "int8", "awq", "gptq",
    # Inference engines
    "vllm", "lmstudio", "mlx", "llama.cpp", "tensorrt-llm", "trt-llm",
    "text-generation-inference", "tgi", "llamafile", "koboldcpp", "sglang",
    # GPU / Nvidia
    "nvidia", "cuda", "tensorrt", "h100", "a100", "rtx", "gpu inference",
    "flash attention", "paged attention", "speculative decoding", "continuous batching",
    # Streaming / chat
    "streaming chat", "chat completion", "function calling", "tool use", "json mode",
    # Hosting patterns
    "self-hosted", "open weights", "model serving", "private ai", "air-gapped",
    # Observability
    "langfuse", "observability", "context caching", "mixture of experts", "moe", "kv cache",
    # Agents & RAG
    "ai agent", "autonomous agent", "agentic", "rag", "retrieval augmented",
    "multi-agent", "agent orchestration", "tool calling", "claude code",
    "aider", "goose", "cursor", "copilot", "devin", "swe-agent", "OpenClaw", "hermes-agent",
    # Fine-tuning
    "lora", "qlora", "fine-tuning", "finetuning", "adapter", "dpo", "rlhf", "orpo",
    # Models we care about
    "qwen", "deepseek", "mistral", "llama", "phi", "gemma", "hermes",
    "yi ", "command-r", "mixtral", "nemotron", "gpt-5", "claude", "gemini",
    # General AI infra
    "openai api", "anthropic", "langchain", "langgraph", "semantic kernel", "llamaindex",
    # New hotness
    "agentic memory", "long context", "1m context", "100k context", "vector database",
    "pinecone", "weaviate", "chroma", "milvus", "postgres", "pgvector",
    "browserbase", "browser-use", "multi-modal", "vision", "computer use",
    # Broader AI world (don't let the feed collapse onto Ollama/local-LLM only)
    "mcp", "model context protocol", "agent framework", "crewai", "autogen",
    "openai agents sdk", "agent sdk", "agentic workflow", "ai coding agent",
    "reasoning model", "o3", "o4", "test-time compute", "inference-time scaling",
    "llm eval", "evals", "swe-bench", "agent benchmark", "guardrails",
    "voice agent", "realtime api", "structured output", "prompt caching",
    "fine-tune", "distillation", "synthetic data", "world model", "diffusion",
    "open source model", "frontier model", "small language model", "slm",
    "ai product", "ai startup", "model release", "benchmark", "leaderboard",
})

# ── Source URLs ────────────────────────────────────────────────────────────────
_ARXIV_API    = "https://export.arxiv.org/api/query"
_HF_API       = "https://huggingface.co/api/models"
_GH_OLLAMA    = "https://api.github.com/repos/ollama/ollama/releases"
_GH_SEARCH    = "https://api.github.com/search/repositories"
_GH_HEADERS   = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}

# Reddit JSON — no auth needed for public subreddits
_REDDIT_SUBS  = ["LocalLLaMA", "MachineLearning", "artificial", "singularity", "tech", "programming"]
_REDDIT_BASE  = "https://www.reddit.com/r/{sub}/new.json?limit=25&sort=new"

# Dev.to articles — public API, no auth
_DEVTO_API    = "https://dev.to/api/articles"

# Lobsters — public RSS, no auth
_LOBSTERS_URL = "https://lobste.rs/rss"

# Product Hunt — use their public JSON endpoint (no auth needed)
_PHUNT_URL    = "https://www.producthunt.com/posts.json"

# Hacker News Firebase API — no auth for top stories
_HN_TOP_API   = "https://hacker-news.firebaseio.com/v0/topstories.json"
_HN_ITEM_API  = "https://hacker-news.firebaseio.com/v0/item/{id}.json"

# Google News RSS
_GNEWS_TERMS  = [
    # Broadened beyond Ollama/local-LLM so the feed reflects the real AI world.
    "AI agent framework",
    "autonomous AI agents",
    "AI coding agent",
    "new LLM model release",
    "agentic AI workflow",
    "model context protocol MCP",
    "reasoning model benchmark",
    "open source LLM",
    "local LLM inference server",  # keep one local-LLM term for our own niche
]
_GNEWS_BASE   = "https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"

# Hacker News via Algolia (fallback) + Firebase (primary)
_HN_API       = "https://hn.algolia.com/api/v1/search"
_HN_USE_FIREBASE = os.environ.get("HN_USE_FIREBASE", "true").lower() != "false"

# Nvidia Developer Blog
_NVIDIA_RSS   = "https://developer.nvidia.com/blog/feed/"

# Papers With Code — trending papers
_PWC_TRENDING = "https://paperswithcode.com/api/v1/papers/?ordering=-github_stars&items_per_page=15"

# AI newsletter RSS feeds (public Substack feeds + others)
_NEWSLETTER_FEEDS: dict[str, str] = {
    "The Batch (deeplearning.ai)": "https://www.deeplearning.ai/the-batch/feed/",
    "Interconnects (Nathan Lambert)": "https://www.interconnects.ai/feed",
    "The AI Edge": "https://newsletter.theaiedge.io/feed",
    "Simon Willison's Blog": "https://simonwillison.net/atom/everything/",
    "Sebastian Raschka (Magazine)": "https://magazine.sebastianraschka.com/feed",
}

FETCH_INTERVAL_HOURS = 6
MIN_RELEVANCE        = 0.25
# Fixed relevance saturation: number of keyword hits that yields a max (1.0) score.
# Kept constant so adding keywords broadens coverage instead of lowering all scores.
_SCORE_SATURATION_HITS = 12.0

# An Ollama release is only an actionable digest item when its notes signal new model
# support or an API/behaviour change worth routing work — not for a routine patch. We
# consume Ollama as a service (OLLAMA_BASE), never as a vendored dependency, so a
# version bump on its own is informational, not a "dependency upgrade" task.
# Phrases that on their own announce something for us to act on.
_OLLAMA_ACTIONABLE_KEYWORDS = (
    "new model", "model support", "now supports", "add support", "api change",
    "breaking",
)
# Capability words that are actionable only on a line that also announces
# something new: "Structured outputs on thinking models now apply in a single
# pass, making them faster" (v0.34.4) is a speed-up, not new capability, yet the
# bare word opened a "[Trend Digest]" issue with nothing to do (#1615).
_OLLAMA_CAPABILITY_KEYWORDS = (
    "function calling", "tool call", "tool use", "vision", "embedding",
    "structured output",
)
_OLLAMA_ADDITIVE_WORDS = ("support", "added", "adds ", "introduc", "new ", "now available")


# "v0.40.22-rc2": a test version, replaced by the final one within days.
_TEST_VERSION = re.compile(r"\bv?\d+(?:\.\d+)+-(?:rc|alpha|beta|pre)", re.IGNORECASE)


def _is_test_version(name: str) -> bool:
    return bool(_TEST_VERSION.search(name))


def _ollama_notes_actionable(title: str, body: str) -> bool:
    """True when release notes signal new model/API support, not just fixes."""
    blob = f"{title}\n{body}".lower()
    if any(kw in blob for kw in _OLLAMA_ACTIONABLE_KEYWORDS):
        return True
    return any(
        any(kw in line for kw in _OLLAMA_CAPABILITY_KEYWORDS)
        and any(w in line for w in _OLLAMA_ADDITIVE_WORDS)
        for line in blob.splitlines()
    )

# Reddit user-agent (required or Reddit returns 429/403)
_REDDIT_HEADERS = {"User-Agent": "local-llm-server/4.1 (trend-watcher; +https://github.com/strikersam/local-llm-server)"}


_CACHE_LOCK = threading.Lock()


@dataclass
class TrendAlert:
    source: str
    title: str
    summary: str
    url: str
    relevance_score: float
    published: str
    tags: list[str] = field(default_factory=list)
    found_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "title": self.title,
            "summary": self.summary[:300],
            "url": self.url,
            "relevance_score": round(self.relevance_score, 3),
            "published": self.published,
            "tags": self.tags,
            "found_at": self.found_at,
        }


class TrendWatcher:
    """Fetches AI trend signals from many public sources and surfaces relevant ones."""

    _ALL_SOURCES = frozenset({
        "arxiv", "huggingface", "ollama", "github",
        "reddit", "google_news", "hackernews", "nvidia",
        "paperswithcode", "newsletter",
        "devto", "lobsters", "producthunt",
    })

    def __init__(
        self,
        cache_path: Path | None = None,
        min_relevance: float = MIN_RELEVANCE,
    ) -> None:
        self._cache_path    = cache_path or Path(".claude/state/trend-cache.json")
        self._min_relevance = min_relevance
        self._alerts: list[TrendAlert] = []
        self._seen:   set[str]         = set()
        self._last_fetch:  float = 0.0
        self._fetch_count: int   = 0
        self._load_cache()

    # ── Cache ──────────────────────────────────────────────────────────────────

    def _load_cache(self) -> None:
        with _CACHE_LOCK:
            self._read_cache()

    def _read_cache(self) -> None:
        if not self._cache_path.exists():
            return
        try:
            data = json.loads(self._cache_path.read_text())
            self._seen        = set(data.get("seen", []))
            self._last_fetch  = float(data.get("last_fetch", 0.0))
            self._fetch_count = int(data.get("fetch_count", 0))
            for a in data.get("alerts", []):
                try:
                    alert = TrendAlert(**a)
                    if not (alert.source == "ollama" and _is_test_version(alert.title)):
                        self._alerts.append(alert)
                except Exception:
                    pass
        except Exception as exc:
            log.debug("TrendWatcher: cache load error: %s", exc)

    def _saved_by_others(self) -> tuple[set[str], list[dict[str, Any]]]:
        """What another watcher saved here since we loaded: the poller and the portfolio share the file."""
        try:
            data = json.loads(self._cache_path.read_text())
            mine = {(a.source, a.title) for a in self._alerts}
            return set(data.get("seen", [])), [a for a in data.get("alerts", []) if (a["source"], a["title"]) not in mine]
        except Exception:  # noqa: BLE001 - no file yet, or not ours to read
            return set(), []

    def recent(self, days: float = 7) -> list[TrendAlert]:
        """Alerts found in the last *days*, by any watcher, most relevant first."""
        since = time.time() - days * 86400
        found = {a.title: a for a in self._alerts if a.found_at >= since}
        return sorted(found.values(), key=lambda a: a.relevance_score, reverse=True)

    def _save_cache(self) -> None:
        with _CACHE_LOCK:  # two watchers saving at once lost each other's alerts
            self._write_cache()

    def _write_cache(self) -> None:
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            seen, others = self._saved_by_others()
            alerts = sorted([*others, *(a.as_dict() for a in self._alerts)], key=lambda a: a.get("found_at", 0.0))
            fresh = self._cache_path.with_suffix(".new")
            fresh.write_text(json.dumps({
                "seen":        list(self._seen | seen),
                "last_fetch":  self._last_fetch,
                "fetch_count": self._fetch_count,
                "alerts":      alerts[-200:],
            }, indent=2))
            os.replace(fresh, self._cache_path)
        except Exception as exc:
            log.debug("TrendWatcher: cache save error: %s", exc)

    # ── Relevance scoring ──────────────────────────────────────────────────────

    def _score(self, *texts: str) -> float:
        combined = " ".join(t.lower() for t in texts if t)
        hits = sum(1 for kw in _KEYWORDS if kw in combined)
        # Normalise by a FIXED saturation point (NOT len(_KEYWORDS)) so the keyword
        # set can grow to cover the wider AI world without diluting every score —
        # ~12 keyword hits ⇒ max relevance, matching the original calibration.
        return min(hits / _SCORE_SATURATION_HITS, 1.0)

    def _sig(self, source: str, title: str) -> str:
        return hashlib.sha256(f"{source}:{title}".encode()).hexdigest()[:16]

    def _ts_from_epoch(self, epoch: float | int | None) -> str:
        if not epoch:
            return ""
        try:
            return time.strftime("%Y-%m-%d", time.gmtime(float(epoch)))
        except Exception:
            return ""

    # ── Fetch: arXiv ─────────────────────────────────────────────────────────

    async def _fetch_arxiv(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []
        try:
            r = await client.get(_ARXIV_API, params={
                "search_query": (
                    # Broadened beyond serving/Ollama to the wider agentic-AI world.
                    "ti:llm-agent OR ti:agentic OR ti:multi-agent OR ti:tool-use "
                    "OR ti:llm-reasoning OR ti:code-generation OR ti:llm-evaluation "
                    "OR ti:retrieval-augmented OR ti:llm-routing OR ti:inference-serving "
                    "OR ti:speculative-decoding OR ti:mixture-of-experts "
                    "OR abs:autonomous-agent OR abs:llm-orchestration"
                ),
                "start": 0, "max_results": 20,
                "sortBy": "submittedDate", "sortOrder": "descending",
            }, timeout=20)
            if r.status_code != 200:
                return alerts
            ns = {"a": "http://www.w3.org/2005/Atom"}
            root = ET.fromstring(r.text)  # nosec B314
            for entry in root.findall("a:entry", ns):
                title   = (entry.findtext("a:title", "", ns) or "").strip()
                summary = (entry.findtext("a:summary", "", ns) or "").strip()
                url     = (entry.findtext("a:id", "", ns) or "").strip()
                pub     = (entry.findtext("a:published", "", ns) or "")[:10]
                sig     = self._sig("arxiv", title)
                if sig in self._seen:
                    continue
                score = self._score(title, summary)
                if score >= self._min_relevance:
                    alerts.append(TrendAlert(
                        source="arxiv", title=title[:120], summary=summary[:400],
                        url=url, relevance_score=score, published=pub,
                        tags=["research", "paper"],
                    ))
                    self._seen.add(sig)
        except Exception as exc:
            log.warning("TrendWatcher: arXiv error: %s", exc)
        return alerts

    # ── Fetch: Ollama releases ────────────────────────────────────────────────

    async def _fetch_ollama_releases(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []
        try:
            r = await client.get(_GH_OLLAMA, headers=_GH_HEADERS, timeout=10)
            if r.status_code != 200:
                return alerts
            final = [rel for rel in r.json()
                     if not rel.get("prerelease") and not _is_test_version(rel.get("tag_name", ""))]
            for idx, rel in enumerate(final[:5]):
                tag   = rel.get("tag_name", "")
                title = f"Ollama {tag} released"
                sig   = self._sig("ollama", title)
                if sig in self._seen:
                    continue
                body = (rel.get("body") or "")[:500]
                # Score by content, not a blanket 0.95. The old fixed top score let five
                # routine version bumps headline a digest (#1397). Surface the newest
                # release at a modest baseline (it is our own niche), and older ones in
                # the batch only when their notes score as genuinely relevant — so patch
                # spam collapses to one row instead of five.
                content_score = self._score(title, body)
                is_latest = idx == 0
                if not is_latest and content_score < self._min_relevance:
                    continue
                score = min(0.4 + content_score, 0.9) if is_latest else content_score
                actionable = _ollama_notes_actionable(title, body)
                tags = ["ollama", "release"]
                if actionable:
                    tags += ["model-support", "action-required"]
                alerts.append(TrendAlert(
                    source="ollama", title=title,
                    summary=body or f"New Ollama release {tag}.",
                    url=rel.get("html_url", ""),
                    relevance_score=round(score, 3),
                    published=(rel.get("published_at") or "")[:10],
                    tags=tags,
                ))
                self._seen.add(sig)
        except Exception as exc:
            log.warning("TrendWatcher: Ollama releases error: %s", exc)
        return alerts

    # ── Fetch: HuggingFace trending GGUF models ───────────────────────────────

    async def _fetch_hf_trending(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []
        try:
            r = await client.get(_HF_API, params={
                "sort": "trending", "limit": 25, "filter": "gguf",
            }, timeout=15)
            if r.status_code != 200:
                return alerts
            for m in r.json()[:10]:
                model_id = m.get("modelId") or m.get("id", "")
                if not model_id:
                    continue
                title = f"Trending GGUF model: {model_id}"
                sig   = self._sig("huggingface", title)
                if sig in self._seen:
                    continue
                tags  = m.get("tags", [])
                score = max(self._score(model_id, " ".join(str(t) for t in tags)), 0.5)
                alerts.append(TrendAlert(
                    source="huggingface", title=title,
                    summary=(
                        f"Model `{model_id}` is trending on HuggingFace in GGUF format. "
                        f"Consider adding to the Ollama model registry."
                    ),
                    url=f"https://huggingface.co/{model_id}",
                    relevance_score=score,
                    published=(m.get("lastModified") or "")[:10],
                    tags=["model", "gguf", "ollama-candidate"],
                ))
                self._seen.add(sig)
        except Exception as exc:
            log.warning("TrendWatcher: HuggingFace error: %s", exc)
        return alerts

    # ── Fetch: GitHub trending LLM repos ─────────────────────────────────────

    async def _fetch_github_trending(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []
        try:
            r = await client.get(_GH_SEARCH, headers=_GH_HEADERS, params={
                "q": "local LLM server proxy ollama openai-compatible stars:>200 pushed:>2024-01-01",
                "sort": "updated", "order": "desc", "per_page": 10,
            }, timeout=15)
            if r.status_code != 200:
                return alerts
            for repo in r.json().get("items", [])[:6]:
                full_name = repo.get("full_name", "")
                desc      = repo.get("description") or ""
                stars     = repo.get("stargazers_count", 0)
                sig       = self._sig("github", full_name)
                if sig in self._seen:
                    continue
                score = self._score(full_name, desc, " ".join(repo.get("topics", [])))
                if score >= self._min_relevance:
                    alerts.append(TrendAlert(
                        source="github",
                        title=f"GitHub: {full_name} ({stars:,} ★)",
                        summary=desc[:400],
                        url=repo.get("html_url", ""),
                        relevance_score=score,
                        published=(repo.get("updated_at") or "")[:10],
                        tags=(repo.get("topics", [])[:4] + ["trending-repo"]),
                    ))
                    self._seen.add(sig)
        except Exception as exc:
            log.warning("TrendWatcher: GitHub trending error: %s", exc)
        return alerts

    # ── Fetch: Reddit ─────────────────────────────────────────────────────────

    async def _fetch_reddit(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []
        for sub in _REDDIT_SUBS:
            try:
                r = await client.get(
                    _REDDIT_BASE.format(sub=sub),
                    headers=_REDDIT_HEADERS, timeout=12,
                )
                if r.status_code != 200:
                    continue
                posts = r.json().get("data", {}).get("children", [])
                for post_wrap in posts[:15]:
                    post = post_wrap.get("data", {})
                    title   = (post.get("title") or "").strip()
                    selftext = (post.get("selftext") or "").strip()[:300]
                    url     = post.get("url") or f"https://reddit.com{post.get('permalink','')}"
                    created = self._ts_from_epoch(post.get("created_utc"))
                    sig     = self._sig(f"reddit-{sub}", title)
                    if sig in self._seen or not title:
                        continue
                    score = self._score(title, selftext, sub)
                    if score >= self._min_relevance:
                        alerts.append(TrendAlert(
                            source="reddit",
                            title=f"r/{sub}: {title[:100]}",
                            summary=selftext or f"Hot post in r/{sub}",
                            url=url,
                            relevance_score=score,
                            published=created,
                            tags=[f"r/{sub}", "community", "reddit"],
                        ))
                        self._seen.add(sig)
            except Exception as exc:
                log.debug("TrendWatcher: Reddit r/%s error: %s", sub, exc)
        return alerts

    # ── Fetch: Google News RSS ────────────────────────────────────────────────

    async def _fetch_google_news(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []
        for term in _GNEWS_TERMS[:3]:
            try:
                url = _GNEWS_BASE.format(q=quote_plus(term))
                r = await client.get(url, timeout=15)
                if r.status_code != 200:
                    continue
                root = ET.fromstring(r.text)  # nosec B314
                items = root.findall(".//item")
                for item in items[:8]:
                    title   = (item.findtext("title") or "").strip()
                    desc    = (item.findtext("description") or "").strip()
                    link    = (item.findtext("link") or "").strip()
                    pub_raw = (item.findtext("pubDate") or "")
                    sig     = self._sig("google_news", title)
                    if sig in self._seen or not title:
                        continue
                    score = self._score(title, desc, term)
                    if score >= self._min_relevance:
                        alerts.append(TrendAlert(
                            source="google_news",
                            title=title[:120],
                            summary=desc[:300] or f"Google News result for '{term}'",
                            url=link,
                            relevance_score=score,
                            published=pub_raw[:10] if pub_raw else "",
                            tags=["news", "google-news", "media"],
                        ))
                        self._seen.add(sig)
            except Exception as exc:
                log.debug("TrendWatcher: Google News error term=%r: %s", term, exc)
        return alerts

    # ── Fetch: Hacker News ────────────────────────────────────────────────────

    async def _fetch_hackernews(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []

        if _HN_USE_FIREBASE:
            try:
                r = await client.get(_HN_TOP_API, timeout=10)
                if r.status_code == 200:
                    top_ids = r.json()[:20]
                    for story_id in top_ids:
                        try:
                            r2 = await client.get(_HN_ITEM_API.format(id=story_id), timeout=8)
                            if r2.status_code != 200:
                                continue
                            story = r2.json()
                            if not story:
                                continue
                            title = (story.get("title") or "").strip()
                            url   = story.get("url") or f"https://news.ycombinator.com/item?id={story_id}"
                            pts   = story.get("score") or 0
                            pub   = self._ts_from_epoch(story.get("time"))
                            sig   = self._sig("hackernews", title)
                            if sig in self._seen or not title:
                                continue
                            score = self._score(title, story.get("text") or "")
                            # Relevance is the entry ticket; points only rank. The old
                            # `or pts >= 30` surfaced the whole HN front page — OpenShot,
                            # ReactOS, hobby posts — on popularity alone (#1397).
                            if score >= self._min_relevance:
                                score = max(score, 0.35)
                                alerts.append(TrendAlert(
                                    source="hackernews",
                                    title=f"HN ({pts}pts): {title[:100]}",
                                    summary=f"{pts} points on Hacker News. Score boosted by community interest.",
                                    url=url,
                                    relevance_score=min(score + pts / 800, 1.0),
                                    published=pub,
                                    tags=["hackernews", "community", "discussion"],
                                ))
                                self._seen.add(sig)
                        except Exception:
                            continue
            except Exception as exc:
                log.debug("TrendWatcher: HN Firebase error: %s", exc)

        hn_queries = [
            "local LLM ollama inference",
            "vllm llama.cpp quantization",
            "AI agent autonomous LLM",
        ]
        for q in hn_queries[:2]:
            try:
                r = await client.get(_HN_API, params={
                    "query": q, "tags": "story",
                    "hitsPerPage": 8,
                    "numericFilters": f"created_at_i>{int(time.time()) - 7 * 86400}",
                }, timeout=10)
                if r.status_code != 200:
                    continue
                for hit in r.json().get("hits", []):
                    title = (hit.get("title") or "").strip()
                    url   = hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID','')}"
                    pts   = hit.get("points", 0) or 0
                    pub   = self._ts_from_epoch(hit.get("created_at_i"))
                    sig   = self._sig("hackernews", title)
                    if sig in self._seen or not title:
                        continue
                    score = self._score(title, hit.get("story_text") or "", q)
                    # Relevance gates; points only rank (see the Firebase branch above).
                    if score >= self._min_relevance:
                        score = max(score, 0.35)
                        alerts.append(TrendAlert(
                            source="hackernews",
                            title=f"HN ({pts}pts): {title[:100]}",
                            summary=f"{pts} points on Hacker News. {(hit.get('story_text') or '')[:250]}",
                            url=url,
                            relevance_score=min(score + pts / 1000, 1.0),
                            published=pub,
                            tags=["hackernews", "community", "discussion"],
                        ))
                        self._seen.add(sig)
            except Exception as exc:
                log.debug("TrendWatcher: HN Algolia error: %s", exc)

        # Deduplicate — same story scored by both Firebase and Algolia paths
        seen_sigs: set[str] = set()
        unique: list[TrendAlert] = []
        for a in alerts:
            sig = self._sig(a.source, a.title)
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                unique.append(a)
        return unique

    # ── Fetch: Nvidia Developer Blog ──────────────────────────────────────────

    async def _fetch_nvidia(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []
        try:
            r = await client.get(_NVIDIA_RSS, timeout=15)
            if r.status_code != 200:
                return alerts
            root = ET.fromstring(r.text)  # nosec B314
            items = root.findall(".//item")
            for item in items[:12]:
                title   = (item.findtext("title") or "").strip()
                desc    = (item.findtext("description") or "").strip()
                link    = (item.findtext("link") or "").strip()
                pub_raw = (item.findtext("pubDate") or "")
                sig     = self._sig("nvidia", title)
                if sig in self._seen or not title:
                    continue
                score = self._score(title, desc)
                # Boost GPU-related Nvidia posts
                gpu_terms = ("tensorrt", "cuda", "inference", "llm", "gpu", "h100", "a100", "rtx", "triton")
                if any(t in title.lower() or t in desc.lower() for t in gpu_terms):
                    score = max(score, 0.45)
                if score >= self._min_relevance:
                    alerts.append(TrendAlert(
                        source="nvidia",
                        title=title[:120],
                        summary=desc[:300],
                        url=link,
                        relevance_score=score,
                        published=pub_raw[:10] if pub_raw else "",
                        tags=["nvidia", "gpu", "cuda", "inference"],
                    ))
                    self._seen.add(sig)
        except Exception as exc:
            log.debug("TrendWatcher: Nvidia blog error: %s", exc)
        return alerts

    # ── Fetch: Papers With Code ───────────────────────────────────────────────

    async def _fetch_papers_with_code(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []
        try:
            r = await client.get(_PWC_TRENDING, timeout=15)
            if r.status_code != 200:
                return alerts
            for paper in r.json().get("results", [])[:10]:
                title   = (paper.get("title") or "").strip()
                abstract = (paper.get("abstract") or "").strip()[:350]
                url_paper = paper.get("url_abs") or paper.get("arxiv_id") or ""
                if url_paper and not url_paper.startswith("http"):
                    url_paper = f"https://arxiv.org/abs/{url_paper}"
                pub = (paper.get("published") or "")[:10]
                sig = self._sig("paperswithcode", title)
                if sig in self._seen or not title:
                    continue
                score = self._score(title, abstract)
                if score >= self._min_relevance:
                    alerts.append(TrendAlert(
                        source="paperswithcode",
                        title=title[:120],
                        summary=abstract,
                        url=url_paper,
                        relevance_score=score,
                        published=pub,
                        tags=["research", "paper", "paperswithcode"],
                    ))
                    self._seen.add(sig)
        except Exception as exc:
            log.debug("TrendWatcher: Papers With Code error: %s", exc)
        return alerts

    
    # ── Fetch: Dev.to articles ────────────────────────────────────────────────

    async def _fetch_devto(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []
        tags = ["llm", "artificial-intelligence", "python", "machinelearning", "devops"]
        for tag in tags[:3]:
            try:
                r = await client.get(_DEVTO_API, params={
                    "tag": tag, "per_page": 15, "top": 7,
                }, timeout=12)
                if r.status_code != 200:
                    continue
                for article in r.json()[:10]:
                    title   = (article.get("title") or "").strip()
                    desc    = (article.get("description") or "").strip()
                    url     = article.get("url") or ""
                    pub_raw = (article.get("published_at") or "")[:10]
                    react   = (article.get("public_reactions_count") or 0)
                    sig     = self._sig("devto", title)
                    if sig in self._seen or not title:
                        continue
                    score = self._score(title, desc, tag)
                    # Relevance gates; reactions only rank — a popular off-topic post
                    # under an AI tag should not surface on reaction count alone.
                    if score >= self._min_relevance:
                        score = max(score, 0.35)
                        alerts.append(TrendAlert(
                            source="devto",
                            title=f"Dev.to ({react}👍): {title[:100]}",
                            summary=desc[:300] or f"Dev.to article tagged #{tag}",
                            url=url,
                            relevance_score=min(score + react / 500, 1.0),
                            published=pub_raw,
                            tags=["devto", "community", tag],
                        ))
                        self._seen.add(sig)
            except Exception as exc:
                log.debug("TrendWatcher: Dev.to error tag=%r: %s", tag, exc)
        return alerts

    # ── Fetch: Lobsters ────────────────────────────────────────────────────────

    async def _fetch_lobsters(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []
        try:
            r = await client.get(_LOBSTERS_URL, timeout=12)
            if r.status_code != 200:
                return alerts
            root = ET.fromstring(r.text)  # nosec B314
            items = root.findall(".//item")[:15]
            for item in items:
                title   = (item.findtext("title") or "").strip()
                desc    = (item.findtext("description") or item.findtext("content:encoded") or "").strip()[:300]
                link    = (item.findtext("link") or "").strip()
                pub_raw = (item.findtext("pubDate") or "")[:10]
                sig     = self._sig("lobsters", title)
                if sig in self._seen or not title:
                    continue
                score = self._score(title, desc)
                if score >= self._min_relevance:
                    alerts.append(TrendAlert(
                        source="lobsters",
                        title=f"Lobsters: {title[:100]}",
                        summary=desc or f"Trending on Lobsters",
                        url=link,
                        relevance_score=score,
                        published=pub_raw,
                        tags=["lobsters", "community", "programming"],
                    ))
                    self._seen.add(sig)
        except Exception as exc:
            log.debug("TrendWatcher: Lobsters error: %s", exc)
        return alerts

    # ── Fetch: Product Hunt ────────────────────────────────────────────────────

    async def _fetch_producthunt(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []
        try:
            # Product Hunt public JSON endpoint — no auth for basic access
            r = await client.get(
                "https://www.producthunt.com/v2/frontend/posts/posts.json",
                headers={"Accept": "application/json"},
                timeout=12,
            )
            if r.status_code != 200:
                return alerts
            posts = r.json().get("posts", [])[:15]
            for post in posts:
                title   = (post.get("name") or post.get("title") or "").strip()
                desc    = (post.get("tagline") or post.get("description") or "").strip()
                url     = f"https://www.producthunt.com/posts/{post.get('slug', '')}"
                pub_raw = (post.get("created_at") or "")[:10]
                votes   = post.get("votes_count", 0) or 0
                sig     = self._sig("producthunt", title)
                if sig in self._seen or not title:
                    continue
                score = self._score(title, desc, "AI product launch")
                # Relevance gates; votes only rank — Product Hunt is mostly non-AI, so a
                # high vote count is not a reason to surface an unrelated launch.
                if score >= self._min_relevance:
                    score = max(score, 0.35)
                    alerts.append(TrendAlert(
                        source="producthunt",
                        title=f"Product Hunt ({votes}▲): {title[:100]}",
                        summary=desc[:300] or f"New product on Product Hunt",
                        url=url,
                        relevance_score=min(score + votes / 500, 1.0),
                        published=pub_raw,
                        tags=["producthunt", "launch", "product"],
                    ))
                    self._seen.add(sig)
        except Exception as exc:
            log.debug("TrendWatcher: Product Hunt error: %s", exc)
        return alerts

# ── Fetch: AI newsletters (RSS) ───────────────────────────────────────────

    async def _fetch_newsletters(self, client: httpx.AsyncClient) -> list[TrendAlert]:
        alerts: list[TrendAlert] = []
        for newsletter_name, feed_url in _NEWSLETTER_FEEDS.items():
            try:
                r = await client.get(feed_url, timeout=15)
                if r.status_code != 200:
                    continue
                root = ET.fromstring(r.text)  # nosec B314
                # Support both RSS <item> and Atom <entry>
                ns_atom = {"a": "http://www.w3.org/2005/Atom"}
                items = root.findall(".//item") or root.findall("a:entry", ns_atom)
                for item in items[:8]:
                    title_el  = item.find("title") or item.find("{http://www.w3.org/2005/Atom}title")
                    link_el   = item.find("link")  or item.find("{http://www.w3.org/2005/Atom}link")
                    desc_el   = item.find("description") or item.find("{http://www.w3.org/2005/Atom}summary")
                    pub_el    = item.find("pubDate") or item.find("{http://www.w3.org/2005/Atom}published")
                    title     = (title_el.text or "").strip() if title_el is not None else ""
                    link      = (link_el.text or link_el.get("href", "") if link_el is not None else "")
                    desc      = (desc_el.text or "").strip()[:300] if desc_el is not None else ""
                    pub_raw   = (pub_el.text or "")[:10] if pub_el is not None else ""
                    sig = self._sig(f"newsletter-{newsletter_name}", title)
                    if sig in self._seen or not title:
                        continue
                    score = self._score(title, desc, newsletter_name)
                    if score >= self._min_relevance:
                        alerts.append(TrendAlert(
                            source="newsletter",
                            title=f"[{newsletter_name}] {title[:100]}",
                            summary=desc,
                            url=link,
                            relevance_score=score,
                            published=pub_raw,
                            tags=["newsletter", newsletter_name.lower().replace(" ", "-"), "curated"],
                        ))
                        self._seen.add(sig)
            except Exception as exc:
                log.debug("TrendWatcher: newsletter %r error: %s", newsletter_name, exc)
        return alerts

    # ── Main fetch ────────────────────────────────────────────────────────────

    async def fetch(self) -> list[TrendAlert]:
        """Fetch all sources in parallel; return new alerts sorted by relevance."""
        log.info("TrendWatcher: starting fetch cycle (%d sources)", len(self._ALL_SOURCES))
        async with httpx.AsyncClient(follow_redirects=True) as client:
            results = await asyncio.gather(
                self._fetch_arxiv(client),
                self._fetch_ollama_releases(client),
                self._fetch_hf_trending(client),
                self._fetch_github_trending(client),
                self._fetch_reddit(client),
                self._fetch_google_news(client),
                self._fetch_hackernews(client),
                self._fetch_nvidia(client),
                self._fetch_papers_with_code(client),
                self._fetch_newsletters(client),
                self._fetch_devto(client),
                self._fetch_lobsters(client),
                self._fetch_producthunt(client),
                return_exceptions=True,
            )
        new_alerts: list[TrendAlert] = []
        for r in results:
            if isinstance(r, list):
                new_alerts.extend(r)
            elif isinstance(r, Exception):
                log.debug("TrendWatcher: a source raised: %s", r)

        for alert in new_alerts:
            alert.found_at = time.time()
        new_alerts.sort(key=lambda a: a.relevance_score, reverse=True)
        self._alerts.extend(new_alerts)
        self._last_fetch  = time.time()
        self._fetch_count += 1
        self._save_cache()

        log.info("TrendWatcher: fetch complete — %d new alert(s)", len(new_alerts))
        self._dispatch_to_improvement_loop(new_alerts)
        await self.scope_trends_to_companies(new_alerts)
        return new_alerts

    # ── Improvement loop integration ──────────────────────────────────────────

    def _dispatch_to_improvement_loop(self, alerts: list[TrendAlert]) -> None:
        try:
            from agent.improvement_loop import (
                DetectedIssue, IssueCategory, IssueSeverity, get_improvement_loop,
            )
            loop = get_improvement_loop()
            if not loop:
                return
            for alert in alerts:
                if alert.relevance_score < 0.6:
                    continue
                issue = DetectedIssue(
                    issue_id=f"trend_{self._sig(alert.source, alert.title)}",
                    category=IssueCategory.DOCUMENTATION,
                    severity=IssueSeverity.LOW,
                    title=f"[Trend] {alert.title}",
                    description=(
                        f"Source: {alert.source}\n"
                        f"URL: {alert.url}\n"
                        f"Published: {alert.published}\n\n"
                        f"{alert.summary}\n\n"
                        f"Evaluate if this is actionable for local-llm-server. "
                        f"For Ollama releases: update router/registry.py. "
                        f"For research techniques: create a GitHub issue. "
                        f"For Nvidia GPU features: evaluate TRT-LLM integration."
                    ),
                )
                loop._register_issue(issue)
        except Exception as exc:
            log.debug("TrendWatcher: dispatch error: %s", exc)

    # ── Per-company trend scoping (Autonomy Charter G4) ───────────────────────

    async def scope_trends_to_companies(self, alerts: list[TrendAlert]) -> int:
        """Fan trends out to onboarded companies whose stack matches (G4).

        For each onboarded company, score every alert against the company's
        detected stack and create a scoped task when the relevance clears
        ``TREND_COMPANY_MIN_SCORE``. Research trends are 🟢 autonomous; suggested
        code/infra changes are 🔴 (pause for the Telegram gate). Fully defensive:
        disabled via ``TREND_COMPANY_SCOPING_ENABLED=false`` and a no-op when
        there are no onboarded companies or the stores are unavailable, so it
        never breaks a fetch cycle. Returns the number of scoped tasks created.
        """
        if os.environ.get("TREND_COMPANY_SCOPING_ENABLED", "true").strip().lower() == "false":
            return 0
        if not alerts:
            return 0
        try:
            from agent.trend_scoping import fan_out_trends
            from services.company_graph_store import get_company_graph_store
            from tasks.service import TaskWorkflowService
            from tasks.store import get_task_store

            graph_store = get_company_graph_store()
            companies = await graph_store.list_companies(limit=200)
            if not companies:
                return 0
            from services.self_company import looks_like_self, self_domains

            domains = self_domains("")
            pairs: list[tuple[Any, Any]] = []
            for company in companies:
                if looks_like_self(company, domains):
                    continue  # our own portfolio already evaluates the same trends
                try:
                    graph = await graph_store.get_company_graph(company.id)
                except Exception:  # noqa: BLE001 — one bad company must not abort the sweep
                    graph = None
                pairs.append((company, graph))

            task_store = get_task_store()
            service = TaskWorkflowService(store=task_store)
            created = await fan_out_trends(alerts, pairs, store=task_store, service=service)
            if created:
                log.info(
                    "TrendWatcher: scoped %d task(s) across %d compan(y/ies)",
                    len(created), len(pairs),
                )
            return len(created)
        except Exception as exc:  # noqa: BLE001 — scoping is best-effort
            log.warning("TrendWatcher: per-company scoping failed: %s", exc)
            return 0

    # ── Dispatch to Hermes Agent ─────────────────────────────────────────────

    async def dispatch_high_relevance_to_hermes(self, alerts: list[TrendAlert]) -> None:
        """Dispatch high-relevance alerts to the Hermes sidecar for action.

        Only dispatches for score >= 0.75 and when HERMES_BASE_URL is configured.
        Hermes may then create a GitHub issue or draft PR.

        NOTE: this is intentionally NOT auto-called from ``fetch()``. Creating
        issues/PRs from trends is an outward-facing action that must flow through
        the Gate Matrix (see AUTONOMY_CHARTER §G4) rather than fire automatically.
        Activate it only behind that gated routing. (Previously this body called
        ``asyncio.run()`` from inside the running fetch loop, which always raised.)
        """
        # Explicit feature flag (default off): creating issues/PRs from trends is an
        # outward-facing action, so it must be opted into deliberately — not merely
        # implied by HERMES_BASE_URL being set.
        if os.environ.get("TREND_HERMES_DISPATCH_ENABLED", "false").strip().lower() != "true":
            log.debug("TrendWatcher: TREND_HERMES_DISPATCH_ENABLED is false — skipping Hermes dispatch")
            return
        hermes_url = os.environ.get("HERMES_BASE_URL")
        if not hermes_url:
            log.debug("TrendWatcher: HERMES_BASE_URL not set — skipping Hermes dispatch")
            return

        for alert in alerts:
            if alert.relevance_score < 0.75:
                continue
            try:
                import httpx as _httpx
                payload = {
                    "task_id": f"trend_{self._sig(alert.source, alert.title)}",
                    "instruction": (
                        f"Evaluate this AI trend and take action if warranted:\n\n"
                        f"Source: {alert.source}\n"
                        f"Title: {alert.title}\n"
                        f"URL: {alert.url}\n"
                        f"Published: {alert.published}\n\n"
                        f"Summary: {alert.summary}\n\n"
                        f"Tags: {', '.join(alert.tags)}\n\n"
                        f"If this trend is actionable for local-llm-server, create a GitHub issue "
                        f"or draft PR. Otherwise, add it to the trend knowledge base."
                    ),
                    "task_type": "research",
                    "timeout_sec": 120,
                    "context": {
                        "source": "trend_watcher",
                        "relevance_score": alert.relevance_score,
                        "dispatched_at": time.time(),
                    },
                }
                async with _httpx.AsyncClient(timeout=10) as _client:
                    _resp = await _client.post(f"{hermes_url.rstrip('/')}/tasks", json=payload)
                # httpx does not raise on 4xx/5xx by default — don't log a non-2xx as success.
                if _resp.status_code >= 400:
                    log.warning(
                        "TrendWatcher: Hermes rejected alert '%s' (status=%s)",
                        alert.title[:40], _resp.status_code,
                    )
                    continue
                log.info("TrendWatcher: dispatched alert %s to Hermes", alert.title[:50])
            except Exception as exc:  # noqa: BLE001 - dispatch is best-effort
                log.warning("TrendWatcher: Hermes dispatch failed for '%s': %s", alert.title[:40], exc)

    # ── Queries ────────────────────────────────────────────────────────────────

    def get_alerts(self, limit: int = 30, source: str | None = None) -> list[dict]:
        alerts = self._alerts
        if source:
            alerts = [a for a in alerts if a.source == source]
        return [a.as_dict() for a in reversed(alerts[-limit:])]

    def get_stats(self) -> dict[str, Any]:
        from datetime import datetime, timezone
        return {
            "total_alerts":  len(self._alerts),
            "unique_seen":   len(self._seen),
            "fetch_count":   self._fetch_count,
            "last_fetch": (
                datetime.fromtimestamp(self._last_fetch, tz=timezone.utc).isoformat()
                if self._last_fetch else None
            ),
            "by_source": {
                s: sum(1 for a in self._alerts if a.source == s)
                for s in self._ALL_SOURCES
            },
            "all_sources": sorted(self._ALL_SOURCES),
        }

    def due_for_fetch(self) -> bool:
        return (time.time() - self._last_fetch) > (FETCH_INTERVAL_HOURS * 3600)


# ── Singleton ──────────────────────────────────────────────────────────────────

_instance: TrendWatcher | None = None


def get_trend_watcher() -> TrendWatcher | None:
    return _instance


def set_trend_watcher(w: TrendWatcher) -> None:
    global _instance
    _instance = w
