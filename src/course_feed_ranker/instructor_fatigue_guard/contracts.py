"""Public contracts for instructor exposure fatigue tracking and cohort seat availability."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FatigueGuardConfig:
    lookback_hours: float = 72.0
    soft_exposure_cap: int = 2
    hard_exposure_cap: int = 4
    penalty_per_exposure: float = 0.16
    min_seat_buffer: int = 0

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "FatigueGuardConfig":
        sec = policy.get("instructor_fatigue") or {}
        return cls(
            lookback_hours=float(sec.get("lookback_hours", 72.0)),
            soft_exposure_cap=int(sec.get("soft_exposure_cap", 2)),
            hard_exposure_cap=int(sec.get("hard_exposure_cap", 4)),
            penalty_per_exposure=float(sec.get("penalty_per_exposure", 0.16)),
            min_seat_buffer=int(sec.get("min_seat_buffer", 0)),
        )


@dataclass(frozen=True)
class InstructorExposureRecord:
    learner_id: str
    instructor_id: str
    cohort_id: str
    exposed_ts: int
    request_id: str


@dataclass(frozen=True)
class InstructorFatigueStatus:
    learner_id: str
    instructor_id: str
    exposures_in_window: int
    fatigue_penalty: float
    hard_suppressed: bool
    fatigue_state: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "learner_id": self.learner_id,
            "instructor_id": self.instructor_id,
            "exposures_in_window": self.exposures_in_window,
            "fatigue_penalty": round(self.fatigue_penalty, 6),
            "hard_suppressed": self.hard_suppressed,
            "fatigue_state": self.fatigue_state,
        }


@dataclass(frozen=True)
class CohortAvailabilityAssessment:
    cohort_id: str
    instructor_id: str
    remaining_seats: int
    seat_capacity: int
    cohort_status: str
    cohort_version: int
    is_full: bool
    instructor_suppressed: bool
    fatigue_penalty: float
    exposures_in_window: int
    eligible: bool
    block_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_id": self.cohort_id,
            "instructor_id": self.instructor_id,
            "remaining_seats": self.remaining_seats,
            "seat_capacity": self.seat_capacity,
            "cohort_status": self.cohort_status,
            "cohort_version": self.cohort_version,
            "is_full": self.is_full,
            "instructor_suppressed": self.instructor_suppressed,
            "fatigue_penalty": round(self.fatigue_penalty, 6),
            "exposures_in_window": self.exposures_in_window,
            "eligible": self.eligible,
            "block_reason": self.block_reason,
        }
