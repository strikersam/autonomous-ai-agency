"""tasks/review_threads.py — review bots' comments no longer keep a verified pull request open.

master takes a pull request only when every review conversation is resolved. A review bot
comments on most of the agency's pull requests and nothing in the agency read those comments,
so even a verified one with green checks stayed blocked for good (found 2026-12-31).

The independent verifier now gets the open comments of bots with the change and has to judge
them. Its verdict names each thread it saw by a fingerprint of the text, and tasks/pr_upkeep.py
resolves only those. A thread that is new or changed since then is judged first. A thread in which anybody but a bot wrote is never touched.
"""
from __future__ import annotations

import hashlib
import logging
import re
from typing import Any

import httpx

log = logging.getLogger("qwen-proxy")

_THREADS = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
pullRequest(number:$number){reviewThreads(first:100){pageInfo{hasNextPage} nodes{id isResolved path
comments(first:50){pageInfo{hasNextPage} nodes{body createdAt author{__typename login}}}}}}}}"""
_RESOLVE = "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{isResolved}}}"
_MAX_JUDGED = 20  # with more than this a person looks at the pull request
_FINDING_CHARS = 6000  # a longer one is left to a person: the verifier would see only part of it
# Only known tags: "List<str>" or "x < y" in a finding is text.
_MARKUP = re.compile(
    r"<!--.*?-->|</?(?:a|b|br|code|dd|details|div|dl|em|h[1-6]|i|img|p|picture|pre|source|span|strong|sub|summary|sup)"
    r"(?:\s+[\w:-]+\s*=[^<>]*|\s*/?)>", re.DOTALL | re.IGNORECASE)


async def _graphql(token: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post("https://api.github.com/graphql", json={"query": query, "variables": variables},
                                 headers={"Authorization": f"Bearer {token}"})
    resp.raise_for_status()
    answer = resp.json()
    if answer.get("errors") or not answer.get("data"):
        raise ValueError("GitHub refused the query")
    return answer["data"]


async def open_threads(repo: str, number: int, token: str) -> list[dict[str, Any]]:
    """The unresolved review threads; raises ValueError when they cannot all be read."""
    owner, name = repo.split("/")
    data = await _graphql(token, _THREADS, {"owner": owner, "name": name, "number": number})
    found = ((data.get("repository") or {}).get("pullRequest") or {}).get("reviewThreads")
    if not found or found["pageInfo"]["hasNextPage"]:
        raise ValueError("not all review threads could be read")
    return [t for t in found["nodes"] if not t["isResolved"]]


def only_bots(thread: dict[str, Any]) -> bool:
    """Whether every comment of *thread* is a bot's, as far as GitHub says who wrote it."""
    comments = thread["comments"]
    return bool(comments["nodes"]) and not comments["pageInfo"]["hasNextPage"] and all(
        (c.get("author") or {}).get("__typename") == "Bot" for c in comments["nodes"])


def fingerprint(thread: dict[str, Any]) -> str:
    """Stands for *thread* with exactly the comments it has now: a reply or an edit changes it."""
    said = [thread["id"], *(f"{c['createdAt']} {c['body']}" for c in thread["comments"]["nodes"])]
    return hashlib.sha256("\0".join(said).encode("utf-8", "replace")).hexdigest()[:16]


def finding(thread: dict[str, Any]) -> str:
    """What the bots say in *thread*, on one line; empty when nothing readable is left or it is too long."""
    text = " ".join(_MARKUP.sub(" ", "\n".join(c["body"] or "" for c in thread["comments"]["nodes"])).split())
    return f"{thread.get('path') or 'the change'}: {text}" if text and len(text) <= _FINDING_CHARS else ""


async def findings_to_judge(repo: str, number: int, token: str | None) -> dict[str, str]:
    """The open comments of bots for the verifier, by fingerprint; empty when they cannot all be read."""
    if not token:
        return {}
    try:
        threads = [t for t in await open_threads(repo, number, token) if only_bots(t)]
        return {fingerprint(t): text for t in threads[:_MAX_JUDGED] if (text := finding(t))}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("Review comments of %s#%s could not be read: %s", repo, number, type(exc).__name__)
        return {}


async def settle(repo: str, number: int, token: str, judged: set[str]) -> str | None:
    """Resolve the open threads once every one of them is among those *judged* by the passing verdict.

    Returns "resolved", "unjudged" when the verifier did not see one of them as it is now, or
    None when there is nothing to do or a person has to look.
    """
    threads = await open_threads(repo, number, token)
    if not threads or len(threads) > _MAX_JUDGED or not all(only_bots(t) and finding(t) for t in threads):
        return None
    if any(fingerprint(t) not in judged for t in threads):
        return "unjudged"
    for thread in threads:
        await _graphql(token, _RESOLVE, {"id": thread["id"]})
    return "resolved"
