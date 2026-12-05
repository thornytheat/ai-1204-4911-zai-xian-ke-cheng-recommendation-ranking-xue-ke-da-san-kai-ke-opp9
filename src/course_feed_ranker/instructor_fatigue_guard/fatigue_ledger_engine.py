"""Instructor exposure fatigue window calculations and full-cohort state gating."""

from __future__ import annotations

from typing import Iterable

from course_feed_ranker.core.cohort_ledger_db import CohortInventoryRecord
from course_feed_ranker.instructor_fatigue_guard.contracts import (
    CohortAvailabilityAssessment,
    FatigueGuardConfig,
    InstructorExposureRecord,
    InstructorFatigueStatus,
)


def compute_window_start_ts(now_ts: int, lookback_hours: float) -> int:
    """Compute inclusive lower bound timestamp for the rolling fatigue lookback window."""
    lookback_seconds = int(max(0.0, float(lookback_hours)) * 3600.0)
    return int(now_ts) - lookback_seconds


def aggregate_instructor_exposures(
    learner_id: str,
    exposures: Iterable[InstructorExposureRecord],
    now_ts: int,
    config: FatigueGuardConfig,
) -> dict[str, InstructorFatigueStatus]:
    """Aggregate recent instructor impressions within [now_ts - lookback, now_ts]."""
    start_ts = compute_window_start_ts(now_ts, config.lookback_hours)
    counts: dict[str, int] = {}
    for rec in exposures:
        if rec.learner_id != learner_id:
            continue
        if start_ts <= rec.exposed_ts <= now_ts:
            counts[rec.instructor_id] = counts.get(rec.instructor_id, 0) + 1

    statuses: dict[str, InstructorFatigueStatus] = {}
    for inst_id, count in sorted(counts.items()):
        statuses[inst_id] = evaluate_instructor_fatigue(learner_id, inst_id, count, config)
    return statuses


def evaluate_instructor_fatigue(
    learner_id: str,
    instructor_id: str,
    exposures_in_window: int,
    config: FatigueGuardConfig,
) -> InstructorFatigueStatus:
    """Translate exposure count into progressive soft penalty or hard suppression."""
    count = max(0, int(exposures_in_window))
    if count >= config.hard_exposure_cap:
        return InstructorFatigueStatus(
            learner_id=learner_id,
            instructor_id=instructor_id,
            exposures_in_window=count,
            fatigue_penalty=1.0,
            hard_suppressed=True,
            fatigue_state="HARD_SUPPRESSED",
        )
    if count >= config.soft_exposure_cap:
        excess = count - config.soft_exposure_cap + 1
        penalty = min(0.75, excess * config.penalty_per_exposure)
        return InstructorFatigueStatus(
            learner_id=learner_id,
            instructor_id=instructor_id,
            exposures_in_window=count,
            fatigue_penalty=penalty,
            hard_suppressed=False,
            fatigue_state="SOFT_PENALIZED",
        )
    mild_penalty = count * (config.penalty_per_exposure * 0.25)
    return InstructorFatigueStatus(
        learner_id=learner_id,
        instructor_id=instructor_id,
        exposures_in_window=count,
        fatigue_penalty=min(0.20, mild_penalty),
        hard_suppressed=False,
        fatigue_state="FRESH" if count == 0 else "MILD",
    )


def evaluate_cohort_seat_and_fatigue(
    cohort: CohortInventoryRecord,
    learner_id: str,
    fatigue_map: dict[str, InstructorFatigueStatus],
    config: FatigueGuardConfig,
) -> CohortAvailabilityAssessment:
    """Gate a cohort by remaining seat balance, status flags, and instructor fatigue."""
    is_full = (
        cohort.remaining_seats <= config.min_seat_buffer
        or cohort.cohort_status.upper() in {"FULL", "CLOSED", "CANCELLED"}
    )
    fatigue = fatigue_map.get(
        cohort.instructor_id,
        evaluate_instructor_fatigue(learner_id, cohort.instructor_id, 0, config),
    )

    block_reasons: list[str] = []
    if is_full:
        block_reasons.append(f"cohort_unavailable:{cohort.cohort_status}:seats={cohort.remaining_seats}")
    if fatigue.hard_suppressed:
        block_reasons.append(
            f"instructor_hard_fatigue:{cohort.instructor_id}:count={fatigue.exposures_in_window}"
        )

    eligible = not block_reasons
    return CohortAvailabilityAssessment(
        cohort_id=cohort.cohort_id,
        instructor_id=cohort.instructor_id,
        remaining_seats=cohort.remaining_seats,
        seat_capacity=cohort.seat_capacity,
        cohort_status=cohort.cohort_status,
        cohort_version=cohort.version,
        is_full=is_full,
        instructor_suppressed=fatigue.hard_suppressed,
        fatigue_penalty=fatigue.fatigue_penalty,
        exposures_in_window=fatigue.exposures_in_window,
        eligible=eligible,
        block_reason=";".join(block_reasons),
    )


def evaluate_cohorts_availability(
    cohorts: Iterable[CohortInventoryRecord],
    learner_id: str,
    fatigue_map: dict[str, InstructorFatigueStatus],
    config: FatigueGuardConfig,
) -> dict[str, CohortAvailabilityAssessment]:
    """Evaluate all candidate cohorts against current seat inventory and fatigue ledger."""
    assessments: dict[str, CohortAvailabilityAssessment] = {}
    for cohort in cohorts:
        assessments[cohort.cohort_id] = evaluate_cohort_seat_and_fatigue(
            cohort=cohort,
            learner_id=learner_id,
            fatigue_map=fatigue_map,
            config=config,
        )
    return assessments
