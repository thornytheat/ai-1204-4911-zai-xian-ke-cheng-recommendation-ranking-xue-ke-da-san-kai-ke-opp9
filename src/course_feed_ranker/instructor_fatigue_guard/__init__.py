"""M5: Instructor rolling-window exposure fatigue ledger and full-cohort blocking."""

from __future__ import annotations

from course_feed_ranker.instructor_fatigue_guard.contracts import (
    CohortAvailabilityAssessment,
    FatigueGuardConfig,
    InstructorExposureRecord,
    InstructorFatigueStatus,
)
from course_feed_ranker.instructor_fatigue_guard.service import InstructorFatigueGuardService

__all__ = [
    "CohortAvailabilityAssessment",
    "FatigueGuardConfig",
    "InstructorExposureRecord",
    "InstructorFatigueStatus",
    "InstructorFatigueGuardService",
]
