"""Half-open [open, close) enrollment window membership and countdown urgency kernel."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from course_feed_ranker.enrollment_clock_decay.contracts import (
    CohortWindowSpec,
    EnrollmentClockConfig,
    WindowUrgencyResult,
)


def classify_half_open_window(now_ts: int, open_ts: int, close_ts: int) -> str:
    """Classify timestamp against half-open interval [open_ts, close_ts).

    Guarantees:
    - now_ts == open_ts -> OPEN
    - now_ts == close_ts -> CLOSED
    - adjacent windows [a, b) and [b, c) partition time without overlap or gap at b.
    """
    if close_ts <= open_ts:
        return "INVALID"
    if now_ts < open_ts:
        return "UPCOMING"
    if open_ts <= now_ts < close_ts:
        return "OPEN"
    return "CLOSED"


def compute_countdown_urgency(
    remaining_hours: float,
    config: EnrollmentClockConfig,
) -> tuple[float, float, str]:
    """Compute bounded monotonic urgency score in [0, 1] and deadline boost as deadline nears."""
    if remaining_hours <= 0.0:
        return 0.0, 0.0, "CLOSED"

    lam = max(1e-4, config.decay_rate_lambda)
    exp_urgency = math.exp(-lam * remaining_hours)

    if remaining_hours <= config.grace_alert_hours:
        tier = "CRITICAL_CLOSING"
        urgency = min(1.0, 0.85 + 0.15 * exp_urgency)
    elif remaining_hours <= config.urgent_horizon_hours:
        tier = "IMMINENT"
        span = max(1.0, config.urgent_horizon_hours - config.grace_alert_hours)
        ratio = (config.urgent_horizon_hours - remaining_hours) / span
        urgency = max(0.0, min(1.0, 0.50 + 0.35 * ratio))
    elif remaining_hours <= config.soft_horizon_hours:
        tier = "STANDARD"
        urgency = max(0.05, min(0.50, 0.50 * exp_urgency))
    else:
        tier = "FAR_HORIZON"
        urgency = max(0.01, min(0.10, 0.12 * exp_urgency))

    boost = min(config.deadline_boost_cap, urgency * config.deadline_boost_cap)
    return urgency, boost, tier


def evaluate_cohort_window(
    spec: CohortWindowSpec,
    now_ts: int,
    config: EnrollmentClockConfig,
) -> WindowUrgencyResult:
    """Evaluate single cohort enrollment window and countdown urgency."""
    state = classify_half_open_window(now_ts, spec.open_ts, spec.close_ts)
    if state != "OPEN":
        remaining_hours = 0.0 if state in {"CLOSED", "INVALID"} else (spec.close_ts - now_ts) / 3600.0
        return WindowUrgencyResult(
            cohort_id=spec.cohort_id,
            evaluated_ts=int(now_ts),
            open_ts=spec.open_ts,
            close_ts=spec.close_ts,
            is_open=False,
            window_state=state,
            remaining_hours=max(0.0, remaining_hours),
            urgency_score=0.0,
            countdown_boost=0.0,
            urgency_tier=state,
        )

    remaining_seconds = spec.close_ts - now_ts
    remaining_hours = remaining_seconds / 3600.0
    urgency, boost, tier = compute_countdown_urgency(remaining_hours, config)
    return WindowUrgencyResult(
        cohort_id=spec.cohort_id,
        evaluated_ts=int(now_ts),
        open_ts=spec.open_ts,
        close_ts=spec.close_ts,
        is_open=True,
        window_state="OPEN",
        remaining_hours=remaining_hours,
        urgency_score=urgency,
        countdown_boost=boost,
        urgency_tier=tier,
    )


def assign_timestamp_to_adjacent_windows(
    now_ts: int,
    windows: Sequence[CohortWindowSpec],
) -> list[str]:
    """Return all cohort IDs whose half-open interval [open_ts, close_ts) contains now_ts."""
    matched: list[str] = []
    for spec in windows:
        if classify_half_open_window(now_ts, spec.open_ts, spec.close_ts) == "OPEN":
            matched.append(spec.cohort_id)
    return matched


def evaluate_batch_windows(
    specs: Iterable[CohortWindowSpec],
    now_ts: int,
    config: EnrollmentClockConfig,
) -> dict[str, WindowUrgencyResult]:
    """Evaluate enrollment window status and countdown urgency for a cohort collection."""
    results: dict[str, WindowUrgencyResult] = {}
    for spec in specs:
        results[spec.cohort_id] = evaluate_cohort_window(spec, now_ts, config)
    return results
