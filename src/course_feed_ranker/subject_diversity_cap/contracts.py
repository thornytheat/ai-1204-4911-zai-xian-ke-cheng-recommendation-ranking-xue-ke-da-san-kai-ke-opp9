"""Public contracts for sliding-window subject diversity reranking and safe ranking metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DiversityCapConfig:
    window_size: int = 3
    max_per_window: int = 1
    max_per_slate_subject: int = 2
    novelty_bonus: float = 0.04
    eval_top_k: int = 6

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "DiversityCapConfig":
        sec = policy.get("subject_diversity") or {}
        return cls(
            window_size=int(sec.get("window_size", 3)),
            max_per_window=int(sec.get("max_per_window", 1)),
            max_per_slate_subject=int(sec.get("max_per_slate_subject", 2)),
            novelty_bonus=float(sec.get("novelty_bonus", 0.04)),
            eval_top_k=int(sec.get("eval_top_k", 6)),
        )


@dataclass(frozen=True)
class RerankedSlateItem:
    rank: int
    cohort_id: str
    course_id: str
    title: str
    subject: str
    instructor_id: str
    is_newcomer: bool
    remaining_seats: int
    cohort_version: int
    calibrated_completion: float
    urgency_score: float
    base_utility: float
    rerank_score: float
    novelty_bonus_applied: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "cohort_id": self.cohort_id,
            "course_id": self.course_id,
            "title": self.title,
            "subject": self.subject,
            "instructor_id": self.instructor_id,
            "is_newcomer": self.is_newcomer,
            "remaining_seats": self.remaining_seats,
            "cohort_version": self.cohort_version,
            "calibrated_completion": round(self.calibrated_completion, 6),
            "urgency_score": round(self.urgency_score, 6),
            "base_utility": round(self.base_utility, 6),
            "rerank_score": round(self.rerank_score, 6),
            "novelty_bonus_applied": round(self.novelty_bonus_applied, 6),
        }


@dataclass(frozen=True)
class SlateEvaluationMetrics:
    ndcg_at_k: float
    precision_at_k: float
    recall_at_k: float
    mrr: float
    subject_entropy: float
    distinct_subjects: int
    window_violation_count: int
    empty_positive_guard: bool
    empty_slate_guard: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "precision_at_k": round(self.precision_at_k, 6),
            "recall_at_k": round(self.recall_at_k, 6),
            "mrr": round(self.mrr, 6),
            "subject_entropy": round(self.subject_entropy, 6),
            "distinct_subjects": self.distinct_subjects,
            "window_violation_count": self.window_violation_count,
            "empty_positive_guard": self.empty_positive_guard,
            "empty_slate_guard": self.empty_slate_guard,
        }


@dataclass(frozen=True)
class SubjectDiversityOutcome:
    slate: tuple[RerankedSlateItem, ...] = field(default_factory=tuple)
    deferred_cohort_ids: tuple[str, ...] = field(default_factory=tuple)
    subject_counts: dict[str, int] = field(default_factory=dict)
    metrics: SlateEvaluationMetrics | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "slate": [item.to_dict() for item in self.slate],
            "deferred_cohort_ids": list(self.deferred_cohort_ids),
            "subject_counts": dict(self.subject_counts),
            "metrics": self.metrics.to_dict() if self.metrics else None,
        }
