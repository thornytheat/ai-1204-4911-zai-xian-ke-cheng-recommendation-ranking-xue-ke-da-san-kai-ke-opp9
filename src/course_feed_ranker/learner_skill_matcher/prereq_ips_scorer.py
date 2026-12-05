"""Core prerequisite readiness & SNIPS position-debiased affinity scorer."""

from __future__ import annotations

import math
from typing import Iterable

from course_feed_ranker.learner_skill_matcher.contracts import (
    CourseSkillRequirement,
    InteractionLogRecord,
    LearnerSkillEvent,
    LearnerSkillProfile,
    SkillMatchAssessment,
    SkillMatcherConfig,
)


def compute_temporal_mastery_decay(age_seconds: int, half_life_days: float) -> float:
    """Apply smooth exponential forgetting decay to older skill certifications."""
    if age_seconds <= 0:
        return 1.0
    half_life_seconds = max(1.0, half_life_days * 86400.0)
    decay = math.exp(-math.log(2.0) * (age_seconds / half_life_seconds))
    return max(0.35, min(1.0, decay))


def filter_causal_skill_events(
    events: Iterable[LearnerSkillEvent],
    request_ts: int,
) -> tuple[list[LearnerSkillEvent], list[LearnerSkillEvent]]:
    """Enforce causal timestamp boundary: strictly block future completion events."""
    valid_events: list[LearnerSkillEvent] = []
    leaked_events: list[LearnerSkillEvent] = []
    for ev in events:
        if ev.completed_at_ts > request_ts:
            leaked_events.append(ev)
        else:
            valid_events.append(ev)
    return valid_events, leaked_events


def compute_clipped_ips_weight(
    propensity: float,
    propensity_floor: float,
    max_ips_weight: float,
) -> float:
    """Compute bounded inverse propensity weight for position-bias correction."""
    safe_prop = max(propensity_floor, min(1.0, float(propensity)))
    raw_weight = 1.0 / safe_prop
    return min(max_ips_weight, raw_weight)


def build_point_in_time_skill_profile(
    learner_id: str,
    request_ts: int,
    skill_events: Iterable[LearnerSkillEvent],
    interaction_logs: Iterable[InteractionLogRecord],
    config: SkillMatcherConfig,
) -> LearnerSkillProfile:
    """Construct causal point-in-time mastery vector and SNIPS-debiased subject affinity."""
    valid_events, leaked_events = filter_causal_skill_events(skill_events, request_ts)

    mastered: dict[str, float] = {}
    for ev in sorted(valid_events, key=lambda item: item.completed_at_ts):
        clamped_score = max(0.0, min(1.0, float(ev.score)))
        age_sec = max(0, request_ts - ev.completed_at_ts)
        decayed = clamped_score * compute_temporal_mastery_decay(
            age_sec, config.mastery_decay_half_life_days
        )
        previous = mastered.get(ev.skill, 0.0)
        mastered[ev.skill] = max(previous, decayed)

    # Also enforce causal timestamp boundary on interaction logs
    valid_logs: list[InteractionLogRecord] = []
    leaked_log_count = 0
    for rec in interaction_logs:
        if rec.event_ts > request_ts:
            leaked_log_count += 1
        else:
            valid_logs.append(rec)

    weighted_reward_sum: dict[str, float] = {}
    weight_sum: dict[str, float] = {}
    raw_reward_sum: dict[str, float] = {}
    raw_count: dict[str, int] = {}

    for rec in valid_logs:
        clipped_reward = max(0.0, min(1.0, float(rec.reward)))
        ips_w = compute_clipped_ips_weight(
            rec.propensity, config.propensity_floor, config.max_ips_weight
        )
        subj = rec.subject
        weighted_reward_sum[subj] = weighted_reward_sum.get(subj, 0.0) + ips_w * clipped_reward
        weight_sum[subj] = weight_sum.get(subj, 0.0) + ips_w
        raw_reward_sum[subj] = raw_reward_sum.get(subj, 0.0) + clipped_reward
        raw_count[subj] = raw_count.get(subj, 0) + 1

    # Self-Normalized IPS (SNIPS) per subject with mild total-weight scaling
    subject_ips_affinity: dict[str, float] = {}
    subject_raw_affinity: dict[str, float] = {}
    max_total_ips_mass = max(weighted_reward_sum.values(), default=0.0)
    max_total_raw_mass = max(raw_reward_sum.values(), default=0.0)

    for subj in sorted(weight_sum):
        snips_mean = weighted_reward_sum[subj] / max(1e-9, weight_sum[subj])
        relative_mass = (
            weighted_reward_sum[subj] / max_total_ips_mass if max_total_ips_mass > 0.0 else 0.0
        )
        # Blend SNIPS unbiased mean reward with relative debiased engagement strength
        subject_ips_affinity[subj] = max(0.0, min(1.0, 0.55 * snips_mean + 0.45 * relative_mass))

        raw_mean = raw_reward_sum[subj] / max(1, raw_count[subj])
        raw_mass = raw_reward_sum[subj] / max_total_raw_mass if max_total_raw_mass > 0.0 else 0.0
        subject_raw_affinity[subj] = max(0.0, min(1.0, 0.55 * raw_mean + 0.45 * raw_mass))

    return LearnerSkillProfile(
        learner_id=learner_id,
        request_ts=request_ts,
        mastered_skills=mastered,
        subject_ips_affinity=subject_ips_affinity,
        subject_raw_affinity=subject_raw_affinity,
        leaked_future_events=tuple(leaked_events),
        leaked_future_logs_dropped=leaked_log_count,
    )


def score_course_prerequisite_fit(
    profile: LearnerSkillProfile,
    requirement: CourseSkillRequirement,
    preferred_subjects: set[str],
    weekly_available_hours: float,
    config: SkillMatcherConfig,
) -> SkillMatchAssessment:
    """Evaluate prerequisite coverage, gap penalties, and SNIPS-debiased subject fit."""
    prereqs = requirement.prerequisites
    if not prereqs:
        prereq_readiness = 0.88
        gap_total = 0.0
        missing_list: list[str] = []
    else:
        coverage_scores: list[float] = []
        gap_total = 0.0
        missing_list = []
        for skill_name, required_level in sorted(prereqs.items()):
            req_val = max(0.05, min(1.0, float(required_level)))
            learner_level = profile.mastered_skills.get(skill_name, config.default_skill_prior)
            ratio = min(1.0, learner_level / req_val)
            coverage_scores.append(ratio)
            if learner_level < req_val:
                gap = req_val - learner_level
                gap_total += gap
                missing_list.append(skill_name)
        mean_coverage = sum(coverage_scores) / len(coverage_scores)
        prereq_readiness = max(0.0, min(1.0, mean_coverage - config.prereq_gap_penalty * gap_total))

    ips_affinity = profile.subject_ips_affinity.get(requirement.subject, 0.30)
    raw_affinity = profile.subject_raw_affinity.get(requirement.subject, 0.30)
    pref_boost = 0.12 if requirement.subject in preferred_subjects else 0.0

    safe_avail = max(1.0, float(weekly_available_hours))
    commitment_ratio = float(requirement.weekly_hours_required) / safe_avail
    overload_penalty = max(0.0, (commitment_ratio - 1.0) * 0.25)

    combined = (
        0.58 * prereq_readiness
        + 0.30 * ips_affinity
        + pref_boost
        - overload_penalty
    )
    combined = max(0.0, min(1.0, combined))

    return SkillMatchAssessment(
        cohort_id=requirement.cohort_id,
        course_id=requirement.course_id,
        subject=requirement.subject,
        prereq_readiness=prereq_readiness,
        prereq_gap_total=gap_total,
        missing_prereqs=tuple(missing_list),
        ips_affinity_score=ips_affinity,
        raw_affinity_score=raw_affinity,
        combined_skill_score=combined,
        weekly_commitment_ratio=commitment_ratio,
        future_leak_blocked_count=len(profile.leaked_future_events) + profile.leaked_future_logs_dropped,
    )
