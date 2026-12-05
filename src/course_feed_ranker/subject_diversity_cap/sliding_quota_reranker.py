"""Sliding-window subject diversity reranker and zero-positive safe metrics."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from course_feed_ranker.cohort_slot_optimizer.contracts import AllocatedCohortCandidate
from course_feed_ranker.subject_diversity_cap.contracts import (
    DiversityCapConfig,
    RerankedSlateItem,
    SlateEvaluationMetrics,
    SubjectDiversityOutcome,
)


def count_sliding_window_violations(
    subjects: Sequence[str],
    window_size: int,
    max_per_window: int,
) -> int:
    """Count contiguous windows of length <= window_size that exceed max_per_window per subject."""
    if not subjects or window_size <= 0 or max_per_window <= 0:
        return 0
    w = int(window_size)
    cap = int(max_per_window)
    violations = 0
    if len(subjects) < w:
        counts: dict[str, int] = {}
        for subj in subjects:
            counts[subj] = counts.get(subj, 0) + 1
        return 1 if any(c > cap for c in counts.values()) else 0

    for start in range(0, len(subjects) - w + 1):
        segment = subjects[start : start + w]
        counts = {}
        for subj in segment:
            counts[subj] = counts.get(subj, 0) + 1
        if any(c > cap for c in counts.values()):
            violations += 1
    return violations


def compute_shannon_subject_entropy(subjects: Sequence[str]) -> float:
    """Compute Shannon entropy in bits over subject distribution safely."""
    total = len(subjects)
    if total == 0:
        return 0.0
    counts: dict[str, int] = {}
    for subj in subjects:
        counts[subj] = counts.get(subj, 0) + 1
    entropy = 0.0
    for c in counts.values():
        p = c / total
        if p > 0.0:
            entropy -= p * math.log2(p)
    return entropy


def evaluate_slate_metrics_safe(
    slate: Sequence[RerankedSlateItem],
    positive_cohort_ids: Iterable[str],
    config: DiversityCapConfig,
) -> SlateEvaluationMetrics:
    """Compute NDCG@K, Precision@K, Recall@K, MRR, and diversity safely on empty positives/slates."""
    pos_set = {str(cid) for cid in positive_cohort_ids}
    top_k = max(1, int(config.eval_top_k))
    sliced = list(slate[:top_k])
    subjects = [item.subject for item in sliced]
    violations = count_sliding_window_violations(
        subjects, config.window_size, config.max_per_window
    )
    entropy = compute_shannon_subject_entropy(subjects)
    distinct_subjects = len(set(subjects))

    empty_slate = len(sliced) == 0
    empty_positive = len(pos_set) == 0

    if empty_slate or empty_positive:
        return SlateEvaluationMetrics(
            ndcg_at_k=0.0,
            precision_at_k=0.0,
            recall_at_k=0.0,
            mrr=0.0,
            subject_entropy=entropy,
            distinct_subjects=distinct_subjects,
            window_violation_count=violations,
            empty_positive_guard=empty_positive,
            empty_slate_guard=empty_slate,
        )

    dcg = 0.0
    hits = 0
    first_hit_rank = 0
    for idx, item in enumerate(sliced, start=1):
        if item.cohort_id in pos_set:
            hits += 1
            dcg += 1.0 / math.log2(idx + 1.0)
            if first_hit_rank == 0:
                first_hit_rank = idx

    ideal_hits = min(len(pos_set), len(sliced))
    idcg = sum(1.0 / math.log2(rank + 1.0) for rank in range(1, ideal_hits + 1))
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
    precision = hits / len(sliced)
    recall = hits / len(pos_set)
    mrr = (1.0 / first_hit_rank) if first_hit_rank > 0 else 0.0

    return SlateEvaluationMetrics(
        ndcg_at_k=ndcg,
        precision_at_k=precision,
        recall_at_k=recall,
        mrr=mrr,
        subject_entropy=entropy,
        distinct_subjects=distinct_subjects,
        window_violation_count=violations,
        empty_positive_guard=False,
        empty_slate_guard=False,
    )


def rerank_with_sliding_subject_cap(
    candidates: Sequence[AllocatedCohortCandidate],
    target_size: int,
    config: DiversityCapConfig,
    positive_cohort_ids: Iterable[str] = (),
) -> SubjectDiversityOutcome:
    """Greedily select highest-utility candidates obeying sliding-window & per-slate subject caps."""
    limit = max(0, int(target_size))
    pool = list(candidates)
    selected: list[RerankedSlateItem] = []
    subject_totals: dict[str, int] = {}
    selected_subjects: list[str] = []

    win_len = max(1, int(config.window_size))
    win_cap = max(1, int(config.max_per_window))
    slate_cap = max(1, int(config.max_per_slate_subject))

    while pool and len(selected) < limit:
        recent_tail = selected_subjects[-(win_len - 1) :] if win_len > 1 else []

        def can_place(cand: AllocatedCohortCandidate) -> bool:
            if subject_totals.get(cand.subject, 0) >= slate_cap:
                return False
            if recent_tail.count(cand.subject) >= win_cap:
                return False
            return True

        feasible = [c for c in pool if can_place(c)]
        if not feasible:
            break

        best_cand: AllocatedCohortCandidate | None = None
        best_score = -1.0
        best_bonus = 0.0
        for cand in feasible:
            bonus = config.novelty_bonus if subject_totals.get(cand.subject, 0) == 0 else 0.0
            score = cand.utility_score + bonus
            if best_cand is None or (score, cand.urgency_score, -ord(cand.cohort_id[0])) > (
                best_score,
                best_cand.urgency_score,
                -ord(best_cand.cohort_id[0]),
            ):
                if best_cand is None or score > best_score or (
                    math.isclose(score, best_score, rel_tol=1e-9, abs_tol=1e-9)
                    and (cand.urgency_score, cand.cohort_id)
                    > (best_cand.urgency_score, best_cand.cohort_id)
                ):
                    best_cand = cand
                    best_score = score
                    best_bonus = bonus

        assert best_cand is not None
        pool.remove(best_cand)
        subject_totals[best_cand.subject] = subject_totals.get(best_cand.subject, 0) + 1
        selected_subjects.append(best_cand.subject)
        selected.append(
            RerankedSlateItem(
                rank=len(selected) + 1,
                cohort_id=best_cand.cohort_id,
                course_id=best_cand.course_id,
                title=best_cand.title,
                subject=best_cand.subject,
                instructor_id=best_cand.instructor_id,
                is_newcomer=best_cand.is_newcomer,
                remaining_seats=best_cand.remaining_seats,
                cohort_version=best_cand.cohort_version,
                calibrated_completion=best_cand.calibrated_completion,
                urgency_score=best_cand.urgency_score,
                base_utility=best_cand.utility_score,
                rerank_score=best_score,
                novelty_bonus_applied=best_bonus,
            )
        )

    deferred_ids = tuple(c.cohort_id for c in pool)
    metrics = evaluate_slate_metrics_safe(selected, positive_cohort_ids, config)
    return SubjectDiversityOutcome(
        slate=tuple(selected),
        deferred_cohort_ids=deferred_ids,
        subject_counts=subject_totals,
        metrics=metrics,
    )
