"""Pure, side-effect-free adjudication helpers for waitlist promotion.

These functions contain no SQL and no I/O so the ruling rules can be unit
tested in isolation and reused by the transactional service.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Mapping

from course_feed_ranker.waitlist_promotion.contracts import (
    ENTRY_WAITING,
    POLICY_HOLD_CONFIRM,
    POLICY_IMMEDIATE_PROMOTE,
    WaitlistPolicyConfig,
)


def canonical_json(payload: Any) -> str:
    """Deterministic JSON serialization used for fingerprints and hashes."""
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fingerprint_payload(payload: Any) -> str:
    """Stable fingerprint of a command's business parameters."""
    return sha256_hex(canonical_json(payload))


def receipt_hash(material: Mapping[str, Any]) -> str:
    """Hash the canonical receipt material (excluding the hash field itself)."""
    return sha256_hex(canonical_json(dict(material)))


def cohort_promotion_gate(
    *,
    cohort_status: str | None,
    close_ts: int,
    now_ts: int,
    config: WaitlistPolicyConfig,
) -> tuple[bool, str]:
    """Decide whether a cohort may still run waitlist promotion.

    Rules (mirroring the half-open enrollment window convention):

    * status in ``closed_statuses`` (CANCELLED / STOPPED / ...) -> blocked;
    * ``now_ts >= close_ts`` means the enrollment/deadline has closed and the
      cohort is 已截止 -> blocked (the exact boundary is already closed);
    * otherwise promotion is allowed.
    """
    status = str(cohort_status or "OPEN").strip().upper()
    if status in {s.upper() for s in config.closed_statuses}:
        return False, f"cohort_{status.lower()}_not_promotable"
    if int(now_ts) >= int(close_ts):
        return False, "enrollment_window_closed"
    return True, "promotable"


def order_waiting_entries(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return WAITING entries in strict FIFO order (stable queue_seq ascending)."""
    waiting = [dict(r) for r in rows if str(r.get("status")) == ENTRY_WAITING]
    waiting.sort(key=lambda r: (int(r["queue_seq"]), str(r.get("entry_id"))))
    return waiting


def current_waiting_positions(rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Map entry_id -> current 1-based rank among WAITING entries."""
    ordered = order_waiting_entries(rows)
    return {str(r["entry_id"]): idx + 1 for idx, r in enumerate(ordered)}


def resolve_policy_mode(
    requested: str | None, config: WaitlistPolicyConfig
) -> str:
    """Return the effective policy for a command (request override or default)."""
    from course_feed_ranker.waitlist_promotion.contracts import normalize_policy

    return normalize_policy(requested, config.default_release_policy)


def is_hold_policy(policy_mode: str) -> bool:
    return policy_mode == POLICY_HOLD_CONFIRM


def is_immediate_policy(policy_mode: str) -> bool:
    return policy_mode == POLICY_IMMEDIATE_PROMOTE
