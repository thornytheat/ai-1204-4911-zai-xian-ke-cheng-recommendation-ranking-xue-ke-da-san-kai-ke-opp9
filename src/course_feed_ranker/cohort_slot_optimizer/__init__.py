"""M6: Cohort seat-aware slot optimizer with Hamilton largest-remainder conservation."""

from __future__ import annotations

from course_feed_ranker.cohort_slot_optimizer.contracts import (
    AllocatedCohortCandidate,
    SlotAllocationPlan,
    SlotOptimizerConfig,
)
from course_feed_ranker.cohort_slot_optimizer.service import CohortSlotOptimizerService

__all__ = [
    "AllocatedCohortCandidate",
    "SlotAllocationPlan",
    "SlotOptimizerConfig",
    "CohortSlotOptimizerService",
]
