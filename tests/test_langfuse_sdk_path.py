"""emit_chat_observation skips the v2-only SDK path on a v3+ client.

`_emit_sdk` calls ``lf.trace()``, which the Langfuse SDK dropped in v3. With the
4.x/5.x this repo installs, every chat trace raised AttributeError, logged
"Langfuse SDK emit failed" and fell back to HTTP. The fallback is the working
path, so it is now taken directly.
"""
from __future__ import annotations

import logging

import langfuse_obs


def _call() -> None:
    langfuse_obs.emit_chat_observation(
        email="a@b.c", department="eng", key_id=None, model="m",
        messages=[{"role": "user", "content": "hi"}], output_text="ok",
        prompt_tokens=1, completion_tokens=1,
    )


def _wire(monkeypatch, client):
    calls = {"http": 0, "sdk": 0}
    monkeypatch.setattr(langfuse_obs, "_langfuse_enabled", lambda: True)
    monkeypatch.setattr(langfuse_obs, "_CLIENT", None)
    monkeypatch.setattr(langfuse_obs, "get_langfuse_client", lambda: client)
    monkeypatch.setattr(langfuse_obs, "_emit_langfuse_http",
                        lambda **_: calls.__setitem__("http", calls["http"] + 1))
    monkeypatch.setattr(langfuse_obs, "_emit_sdk",
                        lambda *_a, **_k: calls.__setitem__("sdk", calls["sdk"] + 1))
    monkeypatch.delenv("LANGFUSE_USE_HTTP_ONLY", raising=False)
    monkeypatch.delenv("MONGO_URL", raising=False)
    return calls


class _V3Client:
    """Stands in for the v3+ SDK client: no trace() method."""

    def flush(self) -> None:
        pass


class _V2Client(_V3Client):
    def trace(self, **_):
        raise AssertionError("not called here; _emit_sdk is stubbed")


def test_v3_client_goes_straight_to_http_without_a_failure_log(monkeypatch, caplog):
    calls = _wire(monkeypatch, _V3Client())
    with caplog.at_level(logging.INFO, logger=langfuse_obs.log.name):
        _call()
    assert calls == {"http": 1, "sdk": 0}
    assert "SDK emit failed" not in caplog.text


def test_v2_client_still_uses_the_sdk(monkeypatch):
    calls = _wire(monkeypatch, _V2Client())
    _call()
    assert calls == {"http": 0, "sdk": 1}


def test_every_chat_uses_the_same_client(monkeypatch):
    """Production 2026-12-25: one client per chat left 10,000 threads and 3,200 dead connections behind."""
    calls, made = _wire(monkeypatch, None), []
    monkeypatch.setattr(langfuse_obs, "get_langfuse_client", lambda: made.append(_V2Client()) or made[-1])
    for _ in range(3):
        _call()
    assert len(made) == 1 and calls["sdk"] == 3


def test_a_chat_does_not_wait_until_langfuse_has_everything():
    """On the shared client, flush() waits for the entries of every other chat too."""
    from unittest.mock import MagicMock

    lf = MagicMock()
    langfuse_obs._emit_sdk(
        lf, email="a@b.c", department="eng", model="m", session_id=None, prompt_id=None, messages=[],
        output_text="ok", prompt_tokens=1, completion_tokens=1, meta={}, task_name="chat",
    )
    lf.trace.return_value.generation.assert_called_once()
    lf.flush.assert_not_called()
