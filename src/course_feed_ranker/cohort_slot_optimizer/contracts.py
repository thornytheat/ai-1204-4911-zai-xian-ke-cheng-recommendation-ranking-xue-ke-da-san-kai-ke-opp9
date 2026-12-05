"""Public contracts for cohort seat-constrained slot allocation and utility scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class SlotOptimizerConfig:
    default_slate_size: int = 6
    newcomer_share: Decimal = Decimal("0.35")
    established_share: Decimal = Decimal("0.65")
    max_per_cohort_slots: int = 1
    weight_completion: float = 0.48
    weight_skill_match: float = 0.24
    weight_urgency: float = 0.20
    weight_fatigue_penalty: float = 0.22

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "SlotOptimizerConfig":
        sec = policy.get("slot_optimizer") or {}
        return cls(
            default_slate_size=int(sec.get("default_slate_size", 6)),
            newcomer_share=Decimal(str(sec.get("newcomer_share", "0.35"))),
            established_share=Decimal(str(sec.get("established_share", "0.65"))),
            max_per_cohort_slots=int(sec.get("max_per_cohort_slots", 1)),
            weight_completion=float(sec.get("weight_completion", 0.48)),
            weight_skill_match=float(sec.get("weight_skill_match", 0.24)),
            weight_urgency=float(sec.get("weight_urgency", 0.20)),
            weight_fatigue_penalty=float(sec.get("weight_fatigue_penalty", 0.22)),
        )


@dataclass(frozen=True)
class AllocatedCohortCandidate:
    cohort_id: str
    course_id: str
    title: str
    subject: str
    instructor_id: str
    is_newcomer: bool
    remaining_seats: int
    cohort_version: int
    calibrated_completion: float
    skill_match_score: float
    urgency_score: float
    countdown_boost: float
    fatigue_penalty: float
    utility_score: float
    allocated_bucket: str
    is_ood_abstained: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_id": self.cohort_id,
            "course_id": self.course_id,
            "title": self.title,
            "subject": self.subject,
            "instructor_id": self.instructor_id,
            "is_newcomer": self.is_newcomer,
            "remaining_seats": self.remaining_seats,
            "cohort_version": self.cohort_version,
            "calibrated_completion": round(self.calibrated_completion, 6),
            "skill_match_score": round(self.skill_match_score, 6),
            "urgency_score": round(self.urgency_score, 6),
            "countdown_boost": round(self.countdown_boost, 6),
            "fatigue_penalty": round(self.fatigue_penalty, 6),
            "utility_score": round(self.utility_score, 6),
            "allocated_bucket": self.allocated_bucket,
            "is_ood_abstained": self.is_ood_abstained,
        }


@dataclass(frozen=True)
class SlotAllocationPlan:
    allocation_id: str
    request_id: str
    learner_id: str
    ledger_version: int
    requested_slots: int
    effective_slots: int
    bucket_quotas: dict[str, int]
    bucket_filled: dict[str, int]
    selected_candidates: tuple[AllocatedCohortCandidate, ...] = field(default_factory=tuple)
    filtered_out: dict[str, str] = field(default_factory=dict)
    quota_conserved: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "allocation_id": self.allocation_id,
            "request_id": self.request_id,
            "learner_id": self.learner_id,
            "ledger_version": self.ledger_version,
            "requested_slots": self.requested_slots,
            "effective_slots": self.effective_slots,
            "bucket_quotas": dict(self.bucket_quotas),
            "bucket_filled": dict(self.bucket_filled),
            "selected_count": len(self.selected_candidates),
            "selected_candidates": [c.to_dict() for c in self.selected_candidates],
            "filtered_out": dict(self.filtered_out),
            "quota_conserved": self.quota_conserved,
        }
