"""Service facade persisting enrollment countdown window audits in SQLite WAL."""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from course_feed_ranker.core.cohort_ledger_db import CohortInventoryRecord, CohortLedgerDB
from course_feed_ranker.enrollment_clock_decay.contracts import (
    CohortWindowSpec,
    EnrollmentClockConfig,
    WindowUrgencyResult,
)
from course_feed_ranker.enrollment_clock_decay.countdown_window_kernel import (
    assign_timestamp_to_adjacent_windows,
    evaluate_batch_windows,
    evaluate_cohort_window,
)


class EnrollmentClockDecayService:
    """Evaluates half-open enrollment windows and logs audit snapshots to SQLite WAL."""

    def __init__(
        self,
        ledger_db: CohortLedgerDB | None = None,
        config: EnrollmentClockConfig | None = None,
    ) -> None:
        self.ledger_db = ledger_db
        self.config = config or EnrollmentClockConfig()

    @classmethod
    def from_policy(
        cls, policy: dict[str, Any], ledger_db: CohortLedgerDB | None = None
    ) -> "EnrollmentClockDecayService":
        return cls(ledger_db=ledger_db, config=EnrollmentClockConfig.from_policy(policy))

    def specs_from_records(
        self, records: Iterable[CohortInventoryRecord]
    ) -> list[CohortWindowSpec]:
        return [
            CohortWindowSpec(
                cohort_id=rec.cohort_id,
                open_ts=rec.open_ts,
                close_ts=rec.close_ts,
            )
            for rec in records
        ]

    def evaluate_single(self, spec: CohortWindowSpec, now_ts: int) -> WindowUrgencyResult:
        return evaluate_cohort_window(spec, now_ts, self.config)

    def resolve_adjacent_membership(
        self, now_ts: int, specs: Sequence[CohortWindowSpec]
    ) -> list[str]:
        return assign_timestamp_to_adjacent_windows(now_ts, specs)

    def evaluate_and_persist(
        self,
        request_id: str,
        specs: Iterable[CohortWindowSpec],
        now_ts: int,
    ) -> dict[str, WindowUrgencyResult]:
        spec_list = list(specs)
        results = evaluate_batch_windows(spec_list, now_ts, self.config)
        if self.ledger_db is not None and results:
            audit_rows = [
                {
                    "request_id": request_id,
                    "cohort_id": res.cohort_id,
                    "evaluated_ts": res.evaluated_ts,
                    "open_ts": res.open_ts,
                    "close_ts": res.close_ts,
                    "window_state": res.window_state,
                    "urgency_score": res.urgency_score,
                }
                for res in results.values()
            ]
            self.ledger_db.record_window_audits(audit_rows)
        return results

    def filter_open_cohort_ids(self, results: dict[str, WindowUrgencyResult]) -> list[str]:
        return [cid for cid, res in results.items() if res.is_open]
