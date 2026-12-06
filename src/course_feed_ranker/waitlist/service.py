"""Compatibility re-export of the canonical waitlist service module."""

from __future__ import annotations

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

WaitlistService = WaitlistPromotionService

__all__ = [
    "WaitlistPromotionService",
    "WaitlistService",
    "WaitlistError",
    "WaitlistValidationError",
    "WaitlistNotFoundError",
    "WaitlistConflictError",
    "WaitlistClosedError",
    "WaitlistFullError",
    "IdempotencyKeyConflictError",
]
