"""M3: Enrollment countdown urgency decay and half-open [open, close) window evaluation."""

from __future__ import annotations

from course_feed_ranker.enrollment_clock_decay.contracts import (
    CohortWindowSpec,
    EnrollmentClockConfig,
    WindowUrgencyResult,
)
from course_feed_ranker.enrollment_clock_decay.service import EnrollmentClockDecayService

__all__ = [
    "CohortWindowSpec",
    "EnrollmentClockConfig",
    "WindowUrgencyResult",
    "EnrollmentClockDecayService",
]
