"""Unit tests for M4 subject_diversity_cap covering sliding-window caps and ."""

from __future__ import annotations

import unittest

from course_feed_ranker.cohort_slot_optimizer.contracts import AllocatedCohortCandidate
from course_feed_ranker.subject_diversity_cap.contracts import DiversityCapConfig
from course_feed_ranker.subject_diversity_cap.service import SubjectDiversityCapService


def _make_cand(cid: str, subject: str, utility: float, urgency: float = 0.5) -> AllocatedCohortCandidate:
    return AllocatedCohortCandidate(
        cohort_id=cid,
        course_id=f"CRS-{cid}",
        title=f"Course {cid}",
        subject=subject,
        instructor_id=f"INS-{cid}",
        is_newcomer=False,
        remaining_seats=10,
        cohort_version=1,
        calibrated_completion=0.75,
        skill_match_score=0.75,
        urgency_score=urgency,
        countdown_boost=0.15,
        fatigue_penalty=0.0,
        utility_score=utility,
        allocated_bucket="established",
    )


class TestSubjectDiversityCap(unittest.TestCase):
    def setUp(self) -> None:
        self.config = DiversityCapConfig(
            window_size=3,
            max_per_window=1,
            max_per_slate_subject=2,
            novelty_bonus=0.04,
            eval_top_k=6,
        )
        self.service = SubjectDiversityCapService(self.config)

    def test_sliding_window_prevents_same_subject_clustering(self) -> None:
        cands = [
            _make_cand("CS1", "computer_science", 0.95),
            _make_cand("CS2", "computer_science", 0.92),
            _make_cand("CS3", "computer_science", 0.89),
            _make_cand("M1", "mathematics", 0.85),
            _make_cand("DE1", "data_engineering", 0.82),
            _make_cand("EC1", "economics", 0.78),
        ]
        outcome = self.service.rerank(cands, target_size=5, positive_cohort_ids=["CS1", "M1"])
        ok, violations = self.service.verify_window_compliance(outcome.slate)
        self.assertTrue(ok)
        self.assertEqual(violations, 0)
        # First 3 slots must all have distinct subjects under window_size=3, max_per_window=1
        top3_subjects = [item.subject for item in outcome.slate[:3]]
        self.assertEqual(len(set(top3_subjects)), 3)
        # CS3 exceeds per-slate cap 2 so it must be deferred
        self.assertIn("CS3", outcome.deferred_cohort_ids)

    def test_empty_positive_set_safe_metrics(self) -> None:
        """Empty ground-truth positives must return 0.0 metrics without ZeroDivisionError."""
        cands = [
            _make_cand("CS1", "computer_science", 0.90),
            _make_cand("M1", "mathematics", 0.85),
        ]
        outcome = self.service.rerank(cands, target_size=2, positive_cohort_ids=[])
        assert outcome.metrics is not None
        self.assertTrue(outcome.metrics.empty_positive_guard)
        self.assertFalse(outcome.metrics.empty_slate_guard)
        self.assertEqual(outcome.metrics.ndcg_at_k, 0.0)
        self.assertEqual(outcome.metrics.precision_at_k, 0.0)
        self.assertEqual(outcome.metrics.recall_at_k, 0.0)
        self.assertEqual(outcome.metrics.mrr, 0.0)
        self.assertGreater(outcome.metrics.subject_entropy, 0.0)

    def test_empty_slate_safe_metrics(self) -> None:
        """Empty candidate slate must return 0.0 metrics and empty_slate_guard=True."""
        outcome = self.service.rerank([], target_size=4, positive_cohort_ids=["CS1"])
        assert outcome.metrics is not None
        self.assertEqual(len(outcome.slate), 0)
        self.assertTrue(outcome.metrics.empty_slate_guard)
        self.assertFalse(outcome.metrics.empty_positive_guard)
        self.assertEqual(outcome.metrics.ndcg_at_k, 0.0)
        self.assertEqual(outcome.metrics.subject_entropy, 0.0)
        self.assertEqual(outcome.metrics.window_violation_count, 0)

    def test_perfect_ranking_yields_ndcg_one(self) -> None:
        cands = [
            _make_cand("CS1", "computer_science", 0.95),
            _make_cand("M1", "mathematics", 0.88),
            _make_cand("DE1", "data_engineering", 0.72),
        ]
        outcome = self.service.rerank(cands, target_size=3, positive_cohort_ids=["CS1", "M1"])
        assert outcome.metrics is not None
        self.assertAlmostEqual(outcome.metrics.ndcg_at_k, 1.0, places=6)
        self.assertAlmostEqual(outcome.metrics.mrr, 1.0, places=6)
        self.assertAlmostEqual(outcome.metrics.recall_at_k, 1.0, places=6)

    def test_novelty_bonus_promotes_unseen_subject_when_close(self) -> None:
        cfg = DiversityCapConfig(window_size=2, max_per_window=2, max_per_slate_subject=3, novelty_bonus=0.05)
        svc = SubjectDiversityCapService(cfg)
        cands = [
            _make_cand("CS1", "computer_science", 0.90),
            _make_cand("CS2", "computer_science", 0.82),
            _make_cand("M1", "mathematics", 0.80),
        ]
        outcome = svc.rerank(cands, target_size=3)
        self.assertEqual(outcome.slate[0].cohort_id, "CS1")
        # M1 gets +0.05 novelty bonus (0.85 > 0.82)
        self.assertEqual(outcome.slate[1].cohort_id, "M1")
        self.assertAlmostEqual(outcome.slate[1].novelty_bonus_applied, 0.05, places=6)

    def test_subject_mix_summary_reports_shares(self) -> None:
        cands = [
            _make_cand("CS1", "computer_science", 0.90),
            _make_cand("M1", "mathematics", 0.85),
            _make_cand("DE1", "data_engineering", 0.80),
            _make_cand("CS2", "computer_science", 0.75),
        ]
        outcome = self.service.rerank(cands, target_size=4)
        mix = self.service.summarize_subject_mix(outcome)
        self.assertEqual(mix["total_items"], 4)
        self.assertEqual(mix["subject_counts"]["computer_science"], 2)
        self.assertAlmostEqual(mix["subject_shares"]["computer_science"], 0.5, places=4)


if __name__ == "__main__":
    unittest.main()
