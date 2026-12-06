"""Short-path compatibility facade for the waitlist promotion subsystem.

The canonical implementation lives in
:mod:`course_feed_ranker.waitlist_promotion`; this package re-exports the same
public surface so callers may use either ``course_feed_ranker.waitlist`` or
``course_feed_ranker.waitlist_promotion``.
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
    WaitlistError,
    WaitlistFullError,
    WaitlistNotFoundError,
    WaitlistPromotionService,
    WaitlistValidationError,
)

# Short, domain-oriented aliases.
WaitlistService = WaitlistPromotionService
WaitlistQueueService = WaitlistPromotionService
PromotionService = WaitlistPromotionService

__all__ = [
    "WaitlistPromotionService",
    "WaitlistService",
    "WaitlistQueueService",
    "PromotionService",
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
