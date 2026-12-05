"""Service facade for sliding-window subject diversity reranking and safe evaluation."""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from course_feed_ranker.cohort_slot_optimizer.contracts import AllocatedCohortCandidate
from course_feed_ranker.subject_diversity_cap.contracts import (
    DiversityCapConfig,
    RerankedSlateItem,
    SlateEvaluationMetrics,
    SubjectDiversityOutcome,
)
from course_feed_ranker.subject_diversity_cap.sliding_quota_reranker import (
    count_sliding_window_violations,
    evaluate_slate_metrics_safe,
    rerank_with_sliding_subject_cap,
)


class SubjectDiversityCapService:
    """Enforces sliding-window subject caps and computes zero-positive safe ranking metrics."""

    def __init__(self, config: DiversityCapConfig | None = None) -> None:
        self.config = config or DiversityCapConfig()

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "SubjectDiversityCapService":
        return cls(DiversityCapConfig.from_policy(policy))

    def rerank(
        self,
        candidates: Sequence[AllocatedCohortCandidate],
        target_size: int | None = None,
        positive_cohort_ids: Iterable[str] = (),
    ) -> SubjectDiversityOutcome:
        limit = len(candidates) if target_size is None else int(target_size)
        return rerank_with_sliding_subject_cap(
            candidates=candidates,
            target_size=limit,
            config=self.config,
            positive_cohort_ids=positive_cohort_ids,
        )

    def evaluate_slate(
        self,
        slate: Sequence[RerankedSlateItem],
        positive_cohort_ids: Iterable[str] = (),
    ) -> SlateEvaluationMetrics:
        return evaluate_slate_metrics_safe(
            slate=slate,
            positive_cohort_ids=positive_cohort_ids,
            config=self.config,
        )

    def verify_window_compliance(self, slate: Sequence[RerankedSlateItem]) -> tuple[bool, int]:
        subjects = [item.subject for item in slate]
        violations = count_sliding_window_violations(
            subjects=subjects,
            window_size=self.config.window_size,
            max_per_window=self.config.max_per_window,
        )
        return violations == 0, violations

    def summarize_subject_mix(self, outcome: SubjectDiversityOutcome) -> dict[str, Any]:
        total = len(outcome.slate)
        shares = {
            subj: round(cnt / total, 4) if total > 0 else 0.0
            for subj, cnt in sorted(outcome.subject_counts.items())
        }
        return {
            "total_items": total,
            "subject_counts": dict(outcome.subject_counts),
            "subject_shares": shares,
            "deferred_count": len(outcome.deferred_cohort_ids),
        }
