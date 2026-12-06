"""Compatibility re-export of the canonical waitlist contracts module."""

from __future__ import annotations

from course_feed_ranker.waitlist_promotion.contracts import *  # noqa: F401,F403
from course_feed_ranker.waitlist_promotion.contracts import (
    POLICY_HOLD_CONFIRM,
    POLICY_IMMEDIATE_PROMOTE,
    PromotionReceipt,
    VerificationCheck,
    VerificationReport,
    WaitlistPolicyConfig,
    normalize_policy,
)

__all__ = [
    "WaitlistPolicyConfig",
    "PromotionReceipt",
    "VerificationReport",
    "VerificationCheck",
    "POLICY_IMMEDIATE_PROMOTE",
    "POLICY_HOLD_CONFIRM",
    "normalize_policy",
]
