"""Service facade for learner skill matching and position-debiased affinity profiling."""

from __future__ import annotations

from typing import Any, Iterable

from course_feed_ranker.learner_skill_matcher.contracts import (
    CourseSkillRequirement,
    InteractionLogRecord,
    LearnerSkillEvent,
    LearnerSkillProfile,
    SkillMatchAssessment,
    SkillMatcherConfig,
)
from course_feed_ranker.learner_skill_matcher.prereq_ips_scorer import (
    build_point_in_time_skill_profile,
    score_course_prerequisite_fit,
)


class LearnerSkillMatcherService:
    """Stateless service producing causal skill profiles and course match assessments."""

    def __init__(self, config: SkillMatcherConfig | None = None) -> None:
        self.config = config or SkillMatcherConfig()

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "LearnerSkillMatcherService":
        return cls(SkillMatcherConfig.from_policy(policy))

    def parse_skill_events(self, raw_events: Iterable[dict[str, Any]]) -> list[LearnerSkillEvent]:
        parsed: list[LearnerSkillEvent] = []
        for row in raw_events:
            parsed.append(
                LearnerSkillEvent(
                    skill=str(row["skill"]),
                    score=float(row["score"]),
                    completed_at_ts=int(row["completed_at_ts"]),
                )
            )
        return parsed

    def parse_interaction_logs(
        self, raw_logs: Iterable[dict[str, Any]]
    ) -> list[InteractionLogRecord]:
        parsed: list[InteractionLogRecord] = []
        for row in raw_logs:
            parsed.append(
                InteractionLogRecord(
                    subject=str(row["subject"]),
                    course_id=str(row.get("course_id", "")),
                    position=int(row.get("position", 1)),
                    propensity=float(row.get("propensity", 1.0)),
                    reward=float(row.get("reward", 0.0)),
                    event_ts=int(row["event_ts"]),
                )
            )
        return parsed

    def build_profile(
        self,
        learner_id: str,
        request_ts: int,
        skill_events: Iterable[LearnerSkillEvent],
        interaction_logs: Iterable[InteractionLogRecord],
    ) -> LearnerSkillProfile:
        return build_point_in_time_skill_profile(
            learner_id=learner_id,
            request_ts=int(request_ts),
            skill_events=skill_events,
            interaction_logs=interaction_logs,
            config=self.config,
        )

    def match_candidates(
        self,
        profile: LearnerSkillProfile,
        requirements: Iterable[CourseSkillRequirement],
        preferred_subjects: Iterable[str] = (),
        weekly_available_hours: float = 5.0,
    ) -> dict[str, SkillMatchAssessment]:
        pref_set = {str(s) for s in preferred_subjects}
        results: dict[str, SkillMatchAssessment] = {}
        for req in requirements:
            assessment = score_course_prerequisite_fit(
                profile=profile,
                requirement=req,
                preferred_subjects=pref_set,
                weekly_available_hours=weekly_available_hours,
                config=self.config,
            )
            results[req.cohort_id] = assessment
        return results

    def summarize_debias_shift(self, profile: LearnerSkillProfile) -> dict[str, float]:
        """Return per-subject delta between SNIPS-debiased affinity and raw biased affinity."""
        shift: dict[str, float] = {}
        for subj in sorted(profile.subject_ips_affinity):
            ips_val = profile.subject_ips_affinity[subj]
            raw_val = profile.subject_raw_affinity.get(subj, 0.0)
            shift[subj] = round(ips_val - raw_val, 6)
        return shift
