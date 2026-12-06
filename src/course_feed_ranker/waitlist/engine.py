"""Compatibility re-export of the canonical waitlist promotion engine."""

from __future__ import annotations

from course_feed_ranker.waitlist_promotion.promotion_engine import (
    canonical_json,
    cohort_promotion_gate,
    current_waiting_positions,
    fingerprint_payload,
    is_hold_policy,
    is_immediate_policy,
    order_waiting_entries,
    receipt_hash,
    resolve_policy_mode,
    sha256_hex,
)

__all__ = [
    "canonical_json",
    "sha256_hex",
    "fingerprint_payload",
    "receipt_hash",
    "cohort_promotion_gate",
    "order_waiting_entries",
    "current_waiting_positions",
    "resolve_policy_mode",
    "is_hold_policy",
    "is_immediate_policy",
]
