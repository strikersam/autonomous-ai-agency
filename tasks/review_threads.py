"""tasks/review_threads.py — review bots' comments no longer keep a verified pull request open.

master takes a pull request only when every review conversation is resolved. A review bot
comments on most of the agency's pull requests and nothing in the agency read those comments,
so even a verified one with green checks stayed blocked for good (found 2026-12-31).

The independent verifier now gets the open comments of bots with the change and has to judge
them. tasks/pr_upkeep.py resolves those that were there when it passed the change. A comment
made later is judged first. A thread in which anybody but a bot wrote is never touched.
"""
from __future__ import annotations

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
_FINDING_CHARS = 700
_MARKUP = re.compile(r"<!--.*?-->|<details>.*|<[^>]+>", re.DOTALL)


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


def finding(thread: dict[str, Any]) -> str:
    """The first comment of *thread* as plain text on one line."""
    text = " ".join(_MARKUP.sub(" ", thread["comments"]["nodes"][0]["body"] or "").split())
    return f"{thread.get('path') or 'the change'}: {text[:_FINDING_CHARS]}"


async def findings_to_judge(repo: str, number: int, token: str | None) -> list[str]:
    """The open comments of bots for the verifier; empty when there are none or they cannot be read."""
    if not token:
        return []
    try:
        return [finding(t) for t in await open_threads(repo, number, token) if only_bots(t)][:_MAX_JUDGED]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("Review comments of %s#%s could not be read: %s", repo, number, type(exc).__name__)
        return []


async def settle(repo: str, number: int, token: str, passed_at: str, judged: bool) -> str | None:
    """Resolve what the passing verdict of *passed_at* covered.

    Returns "resolved", "unjudged" when a bot commented after that verdict or the verdict did
    not cover the comments, or None when there is nothing to do or a person has to look.
    """
    threads = await open_threads(repo, number, token)
    if not threads or len(threads) > _MAX_JUDGED or not all(only_bots(t) for t in threads):
        return None
    if not judged or any(c["createdAt"] >= passed_at for t in threads for c in t["comments"]["nodes"]):
        return "unjudged"
    for thread in threads:
        await _graphql(token, _RESOLVE, {"id": thread["id"]})
    return "resolved"
