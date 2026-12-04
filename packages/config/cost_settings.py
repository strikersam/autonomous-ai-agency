"""packages/config/cost_settings.py — the operator control for cost attribution.

* ``COST_ATTRIBUTION_LABEL`` (unset): the project / billing-group label stamped on
  every cost record whose caller does not pass one. Unset records no label, so the
  cost summary keeps its exact pre-label shape.

Read from the environment on every call: a Platform Controls save writes the
process environment, so a change applies to the next recorded call without a
restart.
"""
from __future__ import annotations

import os

# A label is a short project / billing-group name; longer input is truncated so
# a caller that forwards request data cannot grow the per-label aggregates unboundedly.
MAX_COST_LABEL_LEN = 128


def normalize_cost_label(label: str | None) -> str | None:
    """Strip and cap *label*; return ``None`` for a missing or blank label.

    Recording and every label filter go through this, so a filter matches the
    label as it was stored.
    """
    if label is None:
        return None
    return label.strip()[:MAX_COST_LABEL_LEN] or None


def default_cost_label() -> str | None:
    """Return the deployment-wide attribution label, or ``None`` when unset.

    The admin-panel text control stores a comma list; a label is one entry, so
    only the first is used.
    """
    raw = os.environ.get("COST_ATTRIBUTION_LABEL", "")
    return normalize_cost_label(raw.split(",", 1)[0])


def resolve_cost_label(label: str | None) -> str | None:
    """Return the label a cost record carries.

    ``None`` means the caller has no opinion and falls back to the control; an
    explicit empty string opts the record out of labelling.
    """
    if label is None:
        return default_cost_label()
    return normalize_cost_label(label)
