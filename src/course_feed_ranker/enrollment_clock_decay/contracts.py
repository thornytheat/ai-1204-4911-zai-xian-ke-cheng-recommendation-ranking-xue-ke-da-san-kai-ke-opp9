"""Public contracts for half-open enrollment window evaluation and countdown urgency scoring."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EnrollmentClockConfig:
    urgent_horizon_hours: float = 48.0
    soft_horizon_hours: float = 240.0
    decay_rate_lambda: float = 0.028
    deadline_boost_cap: float = 0.42
    grace_alert_hours: float = 6.0

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "EnrollmentClockConfig":
        sec = policy.get("enrollment_clock") or {}
        return cls(
            urgent_horizon_hours=float(sec.get("urgent_horizon_hours", 48.0)),
            soft_horizon_hours=float(sec.get("soft_horizon_hours", 240.0)),
            decay_rate_lambda=float(sec.get("decay_rate_lambda", 0.028)),
            deadline_boost_cap=float(sec.get("deadline_boost_cap", 0.42)),
            grace_alert_hours=float(sec.get("grace_alert_hours", 6.0)),
        )


@dataclass(frozen=True)
class CohortWindowSpec:
    cohort_id: str
    open_ts: int
    close_ts: int

    def validate(self) -> None:
        if self.close_ts <= self.open_ts:
            raise ValueError(
                f"Invalid half-open window for {self.cohort_id}: [{self.open_ts}, {self.close_ts})"
            )


@dataclass(frozen=True)
class WindowUrgencyResult:
    cohort_id: str
    evaluated_ts: int
    open_ts: int
    close_ts: int
    is_open: bool
    window_state: str
    remaining_hours: float
    urgency_score: float
    countdown_boost: float
    urgency_tier: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_id": self.cohort_id,
            "evaluated_ts": self.evaluated_ts,
            "open_ts": self.open_ts,
            "close_ts": self.close_ts,
            "is_open": self.is_open,
            "window_state": self.window_state,
            "remaining_hours": round(self.remaining_hours, 4),
            "urgency_score": round(self.urgency_score, 6),
            "countdown_boost": round(self.countdown_boost, 6),
            "urgency_tier": self.urgency_tier,
        }
