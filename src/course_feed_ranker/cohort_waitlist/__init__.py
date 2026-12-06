"""Compatibility alias package for the waitlist promotion subsystem.

The canonical implementation lives in
``course_feed_ranker.waitlist_promotion``; this package re-exports the same
public surface under the alternate domain name ``cohort_waitlist``.
"""

from __future__ import annotations

from course_feed_ranker.waitlist_promotion.contracts import (
    POLICY_HOLD_CONFIRM,
    POLICY_IMMEDIATE_PROMOTE,
    PromotionReceipt,
    WaitlistPolicyConfig,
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

WaitlistService = WaitlistPromotionService
CohortWaitlistService = WaitlistPromotionService

# Descriptive aliases matching the queue / promotion vocabulary.
WaitlistQueueService = WaitlistPromotionService
PromotionService = WaitlistPromotionService

__all__ = [
    "WaitlistService",
    "CohortWaitlistService",
    "WaitlistQueueService",
    "PromotionService",
    "WaitlistPromotionService",
    "WaitlistPolicyConfig",
    "PromotionReceipt",
    "POLICY_IMMEDIATE_PROMOTE",
    "POLICY_HOLD_CONFIRM",
    "WaitlistError",
    "WaitlistValidationError",
    "WaitlistNotFoundError",
    "WaitlistConflictError",
    "WaitlistClosedError",
    "WaitlistFullError",
    "IdempotencyKeyConflictError",
]
