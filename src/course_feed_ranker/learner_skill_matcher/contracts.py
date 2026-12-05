"""Public data contracts for learner skill profiling and prerequisite matching."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SkillMatcherConfig:
    propensity_floor: float = 0.08
    max_ips_weight: float = 12.0
    prereq_gap_penalty: float = 0.35
    default_skill_prior: float = 0.25
    mastery_decay_half_life_days: float = 180.0

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "SkillMatcherConfig":
        section = policy.get("skill_matcher") or {}
        return cls(
            propensity_floor=float(section.get("propensity_floor", 0.08)),
            max_ips_weight=float(section.get("max_ips_weight", 12.0)),
            prereq_gap_penalty=float(section.get("prereq_gap_penalty", 0.35)),
            default_skill_prior=float(section.get("default_skill_prior", 0.25)),
            mastery_decay_half_life_days=float(section.get("mastery_decay_half_life_days", 180.0)),
        )


@dataclass(frozen=True)
class LearnerSkillEvent:
    skill: str
    score: float
    completed_at_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill": self.skill,
            "score": self.score,
            "completed_at_ts": self.completed_at_ts,
        }


@dataclass(frozen=True)
class InteractionLogRecord:
    subject: str
    course_id: str
    position: int
    propensity: float
    reward: float
    event_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject": self.subject,
            "course_id": self.course_id,
            "position": self.position,
            "propensity": self.propensity,
            "reward": self.reward,
            "event_ts": self.event_ts,
        }


@dataclass(frozen=True)
class CourseSkillRequirement:
    cohort_id: str
    course_id: str
    subject: str
    prerequisites: dict[str, float]
    course_hours: float = 20.0
    weekly_hours_required: float = 4.0


@dataclass(frozen=True)
class LearnerSkillProfile:
    learner_id: str
    request_ts: int
    mastered_skills: dict[str, float]
    subject_ips_affinity: dict[str, float]
    subject_raw_affinity: dict[str, float]
    leaked_future_events: tuple[LearnerSkillEvent, ...] = field(default_factory=tuple)
    leaked_future_logs_dropped: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "learner_id": self.learner_id,
            "request_ts": self.request_ts,
            "mastered_skills": dict(self.mastered_skills),
            "subject_ips_affinity": dict(self.subject_ips_affinity),
            "subject_raw_affinity": dict(self.subject_raw_affinity),
            "leaked_future_events_count": len(self.leaked_future_events),
            "leaked_future_events": [e.to_dict() for e in self.leaked_future_events],
            "leaked_future_logs_dropped": self.leaked_future_logs_dropped,
        }


@dataclass(frozen=True)
class SkillMatchAssessment:
    cohort_id: str
    course_id: str
    subject: str
    prereq_readiness: float
    prereq_gap_total: float
    missing_prereqs: tuple[str, ...]
    ips_affinity_score: float
    raw_affinity_score: float
    combined_skill_score: float
    weekly_commitment_ratio: float
    future_leak_blocked_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_id": self.cohort_id,
            "course_id": self.course_id,
            "subject": self.subject,
            "prereq_readiness": round(self.prereq_readiness, 6),
            "prereq_gap_total": round(self.prereq_gap_total, 6),
            "missing_prereqs": list(self.missing_prereqs),
            "ips_affinity_score": round(self.ips_affinity_score, 6),
            "raw_affinity_score": round(self.raw_affinity_score, 6),
            "combined_skill_score": round(self.combined_skill_score, 6),
            "weekly_commitment_ratio": round(self.weekly_commitment_ratio, 6),
            "future_leak_blocked_count": self.future_leak_blocked_count,
        }
