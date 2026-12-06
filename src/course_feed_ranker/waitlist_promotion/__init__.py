"""M8: Class waitlist queue and verifiable seat-promotion adjudication.

Public entry points::

    from course_feed_ranker.waitlist_promotion import (
        WaitlistPromotionService, WaitlistPolicyConfig, PromotionReceipt,
    )

The service fuses pre-class drop release with FIFO waitlist promotion inside
a single SQLite ``BEGIN IMMEDIATE`` transaction, supports two adjudication
policies (immediate promotion vs hold-pending-confirmation), idempotent same
number retries, closed/cancelled cohort gating, and hash-chained verifiable
promotion receipts.
"""

from __future__ import annotations

from course_feed_ranker.waitlist_promotion.contracts import (
    POLICY_HOLD_CONFIRM,
    POLICY_IMMEDIATE_PROMOTE,
    PromotionReceipt,
    VerificationReport,
    WaitlistPolicyConfig,
    normalize_policy,
)
from course_feed_ranker.waitlist_promotion.service import (
    IdempotencyKeyConflictError,
    WaitlistClosedError,
    WaitlistConflictError,
    WaitlistFullError,
    WaitlistNotFoundError,
    WaitlistPromotionService,
    WaitlistValidationError,
    WaitlistError,
)

__all__ = [
    "WaitlistPromotionService",
    "WaitlistPolicyConfig",
    "PromotionReceipt",
    "VerificationReport",
    "POLICY_IMMEDIATE_PROMOTE",
    "POLICY_HOLD_CONFIRM",
    "normalize_policy",
    "WaitlistError",
    "WaitlistValidationError",
    "WaitlistNotFoundError",
    "WaitlistConflictError",
    "WaitlistClosedError",
    "WaitlistFullError",
    "IdempotencyKeyConflictError",
]
