"""Regression test: production leaked a live MongoDB password in plaintext.

services/company_graph_store.py logged the raw MONGO_URL on every boot —
``mongodb+srv://user:password@host/...`` — putting the database password in
every log aggregator (and, in this incident, directly in a support message).
CLAUDE.md's constitution requires secrets stay env-only and never touch a
log line; ``packages.security.redact.redact_connection_url()`` is the fix,
shared by both call sites that name a connection target
(``services/company_graph_store.py``, ``scripts/register_agent_runtimes.py``)
instead of each reimplementing its own regex.

All credentials below are synthetic — assembled from literal fragments so no
scanner mistakes this file for a second copy of the leaked secret.
"""
from __future__ import annotations

import logging
import time
import traceback

import pytest

from packages.security.redact import redact_connection_url, redact_secrets

_FAKE_USER = "svc" + "acct"
_FAKE_PASSWORD = "test" + "-pw-" + "1234"


class TestRedactConnectionUrl:
    def test_strips_credentials_from_srv_uri(self) -> None:
        raw = f"mongodb+srv://{_FAKE_USER}:{_FAKE_PASSWORD}@cluster0.example.net/?appName=Test"
        redacted = redact_connection_url(raw)
        assert _FAKE_PASSWORD not in redacted
        assert _FAKE_USER not in redacted
        assert "cluster0.example.net" in redacted, "host must stay visible for debugging"

    def test_strips_credentials_from_plain_uri(self) -> None:
        raw = f"mongodb://{_FAKE_USER}:{_FAKE_PASSWORD}@10.0.0.5:27017"
        redacted = redact_connection_url(raw)
        assert _FAKE_PASSWORD not in redacted
        assert "10.0.0.5:27017" in redacted

    def test_a_url_with_no_credentials_is_returned_unchanged(self) -> None:
        raw = "mongodb://localhost:27017"
        assert redact_connection_url(raw) == raw

    def test_percent_encoded_special_characters_in_the_password_are_redacted(self) -> None:
        # A literal "@" in a password must be percent-encoded (%40) to keep
        # the URI's userinfo delimiter unambiguous — this is what a real
        # generated password looks like on the wire.
        raw = f"mongodb+srv://{_FAKE_USER}:pw%40{_FAKE_PASSWORD}@cluster0.example.net/db"
        redacted = redact_connection_url(raw)
        assert f"pw%40{_FAKE_PASSWORD}" not in redacted
        assert "cluster0.example.net" in redacted

    def test_secret_query_parameter_is_redacted_even_with_no_userinfo(self) -> None:
        raw = f"mongodb://cluster0.example.net/db?tlsCertificateKeyFilePassword={_FAKE_PASSWORD}"
        redacted = redact_connection_url(raw)
        assert _FAKE_PASSWORD not in redacted
        assert "tlsCertificateKeyFilePassword=" in redacted, "the key name may stay, only the value is secret"

    def test_secret_query_parameter_is_redacted_alongside_userinfo(self) -> None:
        raw = (
            f"mongodb+srv://{_FAKE_USER}:{_FAKE_PASSWORD}@cluster0.example.net/db"
            f"?retryWrites=true&w=majority&tlsCertificateKeyFilePassword=anotherSecret"
        )
        redacted = redact_connection_url(raw)
        assert _FAKE_PASSWORD not in redacted
        assert "anotherSecret" not in redacted
        # Non-secret query parameters must survive untouched.
        assert "retryWrites=true" in redacted
        assert "w=majority" in redacted


class TestLoggingCallSitesRedactCredentials:
    """Integration coverage: the actual log lines this module emits must
    never carry the raw MONGO_URL, only its redacted form.

    Constructing ``MongoDBStore`` and calling ``_get_db()`` does not connect
    — Motor's ``AsyncIOMotorClient`` is lazy — so this exercises the real
    logging call sites without needing a reachable MongoDB.
    """

    def test_company_graph_store_init_does_not_log_credentials(self, monkeypatch, caplog) -> None:
        import services.company_graph_store as cgs

        fake_url = f"mongodb+srv://{_FAKE_USER}:{_FAKE_PASSWORD}@cluster0.example.net/?appName=Test"
        monkeypatch.setattr(cgs, "MONGO_URL", fake_url)

        with caplog.at_level(logging.INFO, logger="company_graph.store"):
            cgs.CompanyGraphStore(backend="mongodb")

        messages = [r.getMessage() for r in caplog.records]
        assert not any(_FAKE_PASSWORD in m for m in messages), messages
        assert any("cluster0.example.net" in m for m in messages), messages

    def test_mongodb_store_get_db_does_not_log_credentials(self, monkeypatch, caplog) -> None:
        import services.company_graph_store as cgs

        fake_url = f"mongodb://{_FAKE_USER}:{_FAKE_PASSWORD}@10.0.0.5:27017"
        monkeypatch.setattr(cgs, "MONGO_URL", fake_url)
        store = cgs.MongoDBStore()

        with caplog.at_level(logging.INFO, logger="company_graph.store"):
            store._get_db()

        messages = [r.getMessage() for r in caplog.records]
        assert not any(_FAKE_PASSWORD in m for m in messages), messages
        assert any("10.0.0.5:27017" in m for m in messages), messages

    def test_company_graph_store_init_hides_a_password_with_an_unescaped_slash(self, monkeypatch, caplog) -> None:
        import services.company_graph_store as cgs

        monkeypatch.setattr(cgs, "MONGO_URL", f"mongodb://{_FAKE_USER}:left/{_FAKE_PASSWORD}@db.internal:27017/x")
        with caplog.at_level(logging.INFO, logger="company_graph.store"):
            cgs.CompanyGraphStore(backend="mongodb")

        assert _FAKE_PASSWORD not in caplog.text and "left" not in caplog.text
        assert "db.internal:27017" in caplog.text

    def test_shared_state_does_not_log_the_redis_password(self, monkeypatch, caplog) -> None:
        import services.shared_state as shared_state

        monkeypatch.setattr(shared_state, "_REDIS_URL", f"rediss://:left/{_FAKE_PASSWORD}@cache.internal:6379/0")
        monkeypatch.setattr(shared_state, "_backend", None)
        with caplog.at_level(logging.INFO, logger="qwen-proxy"):
            shared_state._get_backend()

        assert _FAKE_PASSWORD not in caplog.text and "left" not in caplog.text
        assert "cache.internal:6379" in caplog.text


@pytest.mark.parametrize("scheme", ["mongodb", "mongodb+srv", "redis", "rediss", "postgresql+asyncpg", "mysql", "amqps"])
@pytest.mark.parametrize("password", ["aa/zz9", "aa@zz9", "aa@b/zz9", "aa/b@zz9", "/zz9", "aa?b/zz9", "aa#b/zz9"])
def test_reserved_characters_in_a_database_password_are_redacted(scheme: str, password: str) -> None:
    raw = f"{scheme}://ana:{password}@db.internal:1234/app?w=1"
    expected = f"{scheme}://***:***@db.internal:1234/app?w=1"
    assert redact_connection_url(raw) == expected
    assert redact_secrets(f"cannot reach {raw} now") == f"cannot reach {expected} now"


def test_a_bare_address_with_a_blank_and_a_slash_in_the_password_is_redacted() -> None:
    assert redact_connection_url("mongodb://ana:my pa/ss@db.internal/x") == "mongodb://***:***@db.internal/x"


@pytest.mark.parametrize("text", [
    "redis://cache.internal:6379/0",
    "mongodb://db.internal/app is down, mail ops@example.com",
    '{"url":"redis://cache.internal/0","owner":"ops@example.com"}',
    "https://registry.example/@scope/pkg",
])
def test_text_without_credentials_is_unchanged(text: str) -> None:
    assert redact_secrets(text) == text


def test_many_addresses_in_one_word_are_redacted_in_linear_time() -> None:
    text = "mongodb://" * 50_000
    start = time.perf_counter()
    assert redact_secrets(text) == text
    assert time.perf_counter() - start < 5


@pytest.mark.parametrize("raw, expected", [
    ("mongodb://a:x/1@h1/db,mongodb://b:y/2@h2/db", "mongodb://***:***@h1/db,mongodb://***:***@h2/db"),
    ('redis://u:a/b"zz9@h:6379/0', "redis://***:***@h:6379/0"),
    ("redis://h:6379/0 is down, mail ops@example.com", "redis://h:6379/0 is down, mail ops@example.com"),
])
def test_both_redactors_keep_hosts_and_words_around_an_address(raw: str, expected: str) -> None:
    assert redact_connection_url(raw) == expected
    assert redact_secrets(raw) == expected


_BROKEN_REDIS_URL = f"redis://default:{_FAKE_PASSWORD}/tail@cache.internal:6379"


async def test_shared_state_error_does_not_quote_the_redis_password(monkeypatch) -> None:
    import services.shared_state as shared_state

    monkeypatch.setattr(shared_state, "_REDIS_URL", _BROKEN_REDIS_URL)
    monkeypatch.setattr(shared_state, "_backend", None)
    with pytest.raises(ValueError, match="REDIS_URL") as caught:
        await shared_state.claim("k", ttl=1)
    assert _FAKE_PASSWORD not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("owner", ["DistributedRateLimiter", "PersistentQueue"])
async def test_llm_pacing_does_not_log_the_redis_password(owner: str, caplog) -> None:
    import packages.llm.distributed as distributed

    with caplog.at_level(logging.INFO):
        assert await getattr(distributed, owner)(redis_url=_BROKEN_REDIS_URL)._ensure_redis() is None
    assert "ValueError" in caplog.text
    assert _FAKE_PASSWORD not in caplog.text


@pytest.mark.parametrize("redact", [redact_connection_url, redact_secrets])
@pytest.mark.parametrize("raw", [
    "mongodb://ana:pw@db.internal/x?tlsCertificateKeyFilePassword=left@zz9",
    "redis://host:6379/0?password=left@zz9",
    "redis://host:6379/0?token=left5678@zz9",
    "redis://ana:left?password=zz9@host:6379/0",
])
def test_an_at_sign_in_a_query_value_never_exposes_the_rest_of_it(redact, raw: str) -> None:
    # Which "@" ends the credentials is ambiguous here, so the whole address is hidden.
    masked = redact(raw)
    assert "left" not in masked and "zz9" not in masked
    assert masked == f"{raw.split('://')[0]}://***/?password=***"


def test_a_base64_password_keeps_its_host() -> None:
    raw = "rediss://:aa/bb+cc=@cache.internal:6380/0"
    assert redact_connection_url(raw) == redact_secrets(raw) == "rediss://***:***@cache.internal:6380/0"


@pytest.mark.parametrize("raw, expected", [
    ("redis://[::1]:6379/0 is down, mail ops@example.com", "redis://[::1]:6379/0 is down, mail ops@example.com"),
    ("mongodb://ana:my pa/ss@db.internal/x now, ops@example.com", "mongodb://***:***@db.internal/x now, ops@example.com"),
    ("mongodb://ana:p@q r/ss@db.internal/x", "mongodb://***:***@db.internal/x"),
    ("redis://ana:my pa/ss@cache is down", "redis://***:***@cache is down"),
])
def test_an_address_at_the_start_of_a_message_keeps_its_host(raw: str, expected: str) -> None:
    assert redact_connection_url(raw) == expected


@pytest.mark.parametrize("raw, expected", [
    ("redis://u:ab@cd/e f@host:6379/0", "redis://***:***@host:6379/0"),
    ("redis://u:ab@cd/e f@host:6379/0 is down, ops@example.com", "redis://***:***@host:6379/0 is down, ops@example.com"),
    ("mongodb://u:ab@cd/e f@db.internal/x", "mongodb://***:***@db.internal/x"),
    ("redis://u:pw@h1:6379/0 failed, trying redis://u:pw@h2:6379/0", "redis://***:***@h1:6379/0 failed, trying redis://***:***@h2:6379/0"),
])
def test_a_host_shaped_piece_of_a_password_is_not_taken_for_the_host(raw: str, expected: str) -> None:
    assert redact_connection_url(raw) == expected


@pytest.mark.parametrize("text, shown, hidden", [
    ("{'url':'redis://u:p@db/0','owner':'ops@example.com'}", ("@db/0'", "'owner':'ops@example.com'"), ("u:p",)),
    ("{'url': 'redis://u:p@db/0', 'owner': 'ops@example.com'}", ("@db/0'", "ops@example.com"), ("u:p",)),
    ("redis://u:aa/bb';cc@host:6379/0", ("@host:6379/0",), ("aa", "bb", "cc")),  # a quote in the password
    ("redis://u:aa/b')c@host:6379/0", ("@host:6379/0",), ("aa", "b'", ")c")),
])
def test_a_single_quote_ends_an_address_only_where_the_value_ends(text, shown, hidden):
    for out in (redact_connection_url(text), redact_secrets(text)):
        assert all(s in out for s in shown) and not any(h in out for h in hidden), out


@pytest.mark.parametrize("url, shown, hidden", [
    ("redis://u:p@h1;redis://v:q@h2", ("@h1;", "@h2"), ("u:p", "v:q")),
    ("redis://u:p@h1,redis://v:q@h2", ("@h1,", "@h2"), ("u:p", "v:q")),
    ("redis://u:ab@cd/e f://g@host:6379/0", ("@host:6379/0",), ("ab", "cd/e", "f://g")),  # not another address
    ("redis://u:pa;redis://ss@host", ("@host",), ("u:pa",)),  # no "@" before it: still one password
])
def test_the_next_database_address_ends_the_first(url, shown, hidden):
    out = redact_connection_url(url)
    assert all(s in out for s in shown) and not any(h in out for h in hidden), out
