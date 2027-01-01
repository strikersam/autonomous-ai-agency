"""Settings of the paid-audit checkout, read at call time.

The checkout runs in test mode only: nothing here names a live PayPal credential, and
:mod:`services.paypal_sandbox` can reach PayPal's sandbox host and no other.

* ``AUDIT_PAYMENTS_ENABLED`` (off): take new orders and payments. Also a dashboard control.
* ``AUDIT_PRICE_EUR`` (199): the price of one audit in whole euros. Also a dashboard control.
* ``PAYPAL_SANDBOX_CLIENT_ID`` / ``PAYPAL_SANDBOX_CLIENT_SECRET``: a PayPal *sandbox* app.
  Without them an order is paid with a simulated payment instead.
"""
from __future__ import annotations

import os

from packages.config.runs_settings import _flag
from packages.config.runs_settings import _seconds as _int_between

# What git needs to reach GitHub through a corporate or container proxy; never a credential.
_NETWORK_KEYS = ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "GIT_SSL_CAINFO", "SSL_CERT_FILE")


def audit_payments_enabled() -> bool:
    """``AUDIT_PAYMENTS_ENABLED``: new orders and payments are accepted (default off)."""
    return _flag("AUDIT_PAYMENTS_ENABLED", False)


def audit_price_cents() -> int:
    """``AUDIT_PRICE_EUR`` (1 to 10000 euros) in cents."""
    return _int_between("AUDIT_PRICE_EUR", 199, 1, 10_000) * 100


def paypal_sandbox_credentials() -> tuple[str, str] | None:
    """The sandbox app's client id and secret, or ``None`` when either is missing."""
    pair = (os.environ.get("PAYPAL_SANDBOX_CLIENT_ID", "").strip(),
            os.environ.get("PAYPAL_SANDBOX_CLIENT_SECRET", "").strip())
    return pair if all(pair) else None


def git_network_env() -> dict[str, str]:
    """Proxy and certificate settings for a git process that gets no other environment."""
    return {k: os.environ[k] for k in _NETWORK_KEYS if os.environ.get(k)}
