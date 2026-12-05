"""Unit tests for M1 learner_skill_matcher covering  and ."""

from __future__ import annotations

import unittest

from course_feed_ranker.learner_skill_matcher.contracts import (
    CourseSkillRequirement,
    InteractionLogRecord,
    LearnerSkillEvent,
    SkillMatcherConfig,
)
from course_feed_ranker.learner_skill_matcher.service import LearnerSkillMatcherService


class TestLearnerSkillMatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.config = SkillMatcherConfig(
            propensity_floor=0.08,
            max_ips_weight=12.0,
            prereq_gap_penalty=0.35,
            default_skill_prior=0.25,
            mastery_decay_half_life_days=180.0,
        )
        self.service = LearnerSkillMatcherService(self.config)

    def test_future_completion_events_blocked(self) -> None:
        """Future completion events strictly after request_ts must never leak into mastery."""
        now_ts = 1796376000
        events = [
            LearnerSkillEvent(skill="python_core", score=0.45, completed_at_ts=now_ts - 10000),
            LearnerSkillEvent(skill="python_core", score=0.99, completed_at_ts=now_ts + 3600),
            LearnerSkillEvent(skill="distributed_db", score=0.96, completed_at_ts=now_ts + 86400),
        ]
        profile = self.service.build_profile("LRN-T42", now_ts, events, [])
        self.assertEqual(len(profile.leaked_future_events), 2)
        self.assertNotIn("distributed_db", profile.mastered_skills)
        self.assertLessEqual(profile.mastered_skills["python_core"], 0.46)

        req = CourseSkillRequirement(
            cohort_id="COH-1",
            course_id="CRS-1",
            subject="computer_science",
            prerequisites={"python_core": 0.80, "distributed_db": 0.75},
        )
        assessment = self.service.match_candidates(profile, [req])["COH-1"]
        self.assertEqual(assessment.future_leak_blocked_count, 2)
        self.assertIn("distributed_db", assessment.missing_prereqs)
        self.assertLess(assessment.prereq_readiness, 0.50)

    def test_exact_request_timestamp_event_is_allowed(self) -> None:
        """ boundary: Event completed exactly at request_ts is causal and retained."""
        now_ts = 1796376000
        events = [
            LearnerSkillEvent(skill="sql_modeling", score=0.88, completed_at_ts=now_ts),
        ]
        profile = self.service.build_profile("LRN-BOUND", now_ts, events, [])
        self.assertEqual(len(profile.leaked_future_events), 0)
        self.assertAlmostEqual(profile.mastered_skills["sql_modeling"], 0.88, places=5)

    def test_snips_position_bias_debiasing(self) -> None:
        """Low-propensity lower-slot click outweighs biased top-slot clicks via SNIPS."""
        now_ts = 1796376000
        logs = [
            InteractionLogRecord("computer_science", "C1", position=1, propensity=0.90, reward=0.85, event_ts=now_ts - 600),
            InteractionLogRecord("computer_science", "C2", position=1, propensity=0.90, reward=0.85, event_ts=now_ts - 500),
            InteractionLogRecord("computer_science", "C3", position=1, propensity=0.90, reward=0.85, event_ts=now_ts - 400),
            InteractionLogRecord("data_engineering", "D1", position=7, propensity=0.12, reward=0.90, event_ts=now_ts - 300),
        ]
        profile = self.service.build_profile("LRN-T50", now_ts, [], logs)
        self.assertGreater(
            profile.subject_ips_affinity["data_engineering"],
            profile.subject_ips_affinity["computer_science"],
        )
        # Raw unadjusted volume favored computer_science (3 top-slot clicks vs 1 bottom-slot click)
        self.assertGreater(
            profile.subject_raw_affinity["computer_science"],
            profile.subject_raw_affinity["data_engineering"],
        )
        shifts = self.service.summarize_debias_shift(profile)
        self.assertGreater(shifts["data_engineering"], 0.0)

    def test_ips_propensity_floor_clips_extreme_weights(self) -> None:
        """ stability: Near-zero propensity is floored and weight-clipped without blowup."""
        now_ts = 1796376000
        logs = [
            InteractionLogRecord("mathematics", "M1", position=20, propensity=0.0001, reward=1.0, event_ts=now_ts - 100),
        ]
        profile = self.service.build_profile("LRN-CLIP", now_ts, [], logs)
        self.assertLessEqual(profile.subject_ips_affinity["mathematics"], 1.0)
        self.assertGreaterEqual(profile.subject_ips_affinity["mathematics"], 0.0)

    def test_future_interaction_logs_also_filtered(self) -> None:
        now_ts = 1796376000
        logs = [
            InteractionLogRecord("economics", "E1", position=2, propensity=0.5, reward=1.0, event_ts=now_ts + 60),
        ]
        profile = self.service.build_profile("LRN-LOG-LEAK", now_ts, [], logs)
        self.assertEqual(profile.leaked_future_logs_dropped, 1)
        self.assertNotIn("economics", profile.subject_ips_affinity)

    def test_prerequisite_overload_and_preferred_subject_scoring(self) -> None:
        now_ts = 1796376000
        events = [
            LearnerSkillEvent(skill="linear_algebra", score=0.90, completed_at_ts=now_ts - 86400),
        ]
        profile = self.service.build_profile("LRN-PREF", now_ts, events, [])
        easy_req = CourseSkillRequirement(
            cohort_id="COH-LIGHT",
            course_id="CRS-LIGHT",
            subject="mathematics",
            prerequisites={"linear_algebra": 0.70},
            weekly_hours_required=3.0,
        )
        heavy_req = CourseSkillRequirement(
            cohort_id="COH-HEAVY",
            course_id="CRS-HEAVY",
            subject="applied_physics",
            prerequisites={"linear_algebra": 0.70},
            weekly_hours_required=12.0,
        )
        res = self.service.match_candidates(
            profile,
            [easy_req, heavy_req],
            preferred_subjects=["mathematics"],
            weekly_available_hours=4.0,
        )
        self.assertGreater(res["COH-LIGHT"].combined_skill_score, res["COH-HEAVY"].combined_skill_score)
        self.assertGreater(res["COH-HEAVY"].weekly_commitment_ratio, 2.0)


if __name__ == "__main__":
    unittest.main()
