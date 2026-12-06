"""Deterministic end-to-end waitlist adjudication scenario for the CLI.

Runs the exact business narrative from the task brief against a fresh SQLite
ledger and returns a JSON-serializable report whose ``checks`` all must pass:

1. full cohort + FIFO waitlist;
2. pre-class drop under IMMEDIATE_PROMOTE -> atomic verifiable receipt;
3. same-number retry returns the original receipt and never moves W2;
4. late drop revocation after the promotion is final -> ruling + tail requeue;
5. HOLD_CONFIRM path: held release, revoke-before-confirm restoration,
   confirm-after-hold promotion and idempotent confirm retry;
6. closed and cancelled cohorts never promote;
7. threaded contention over one seat issues exactly one receipt.
"""

from __future__ import annotations

import tempfile
import threading
from pathlib import Path
from typing import Any

from course_feed_ranker.core.cohort_ledger_db import CohortLedgerDB
from course_feed_ranker.core.cohort_ledger_db import load_rank_policy
from course_feed_ranker.waitlist_promotion.service import WaitlistPromotionService

DEMO_NOW_TS = 1796400000


def _cohort_payload(
    cid: str,
    *,
    capacity: int,
    remaining: int,
    close_offset: int = 86400,
    status: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "cohort_id": cid,
        "course_id": f"CRS-{cid}",
        "title": f"候补演练班级 {cid}",
        "subject": "computer_science",
        "instructor_id": f"INS-{cid}",
        "is_newcomer": False,
        "seat_capacity": capacity,
        "remaining_seats": remaining,
        "open_ts": DEMO_NOW_TS - 86400,
        "close_ts": DEMO_NOW_TS + close_offset,
        "course_hours": 20.0,
        "weekly_hours_required": 4.0,
        "prerequisites": {},
        "head_logits": [1.0],
    }
    if status is not None:
        payload["cohort_status"] = status
    return payload


def _check(checks: list[dict[str, Any]], name: str, passed: bool, detail: str = "") -> bool:
    checks.append({"check": name, "passed": bool(passed), "detail": detail})
    return bool(passed)


def build_waitlist_demo_report(db_path: str | Path | None = None) -> dict[str, Any]:
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None:
        tmp_dir = tempfile.TemporaryDirectory(prefix="waitlist_demo_")
        resolved_db = Path(tmp_dir.name) / "waitlist_demo.sqlite3"
    else:
        resolved_db = Path(db_path)

    try:
        policy = load_rank_policy()
        db = CohortLedgerDB(resolved_db)
        svc = WaitlistPromotionService.from_policy(policy, db)
        checks: list[dict[str, Any]] = []
        timeline: dict[str, Any] = {}

        # ---- Scenario A: immediate release-first adjudication --------------
        db.upsert_cohort(
            _cohort_payload("COH-WL-IMM", capacity=5, remaining=0), DEMO_NOW_TS
        )
        for learner in ("IMM-A", "IMM-B", "IMM-C", "IMM-D", "IMM-E"):
            svc.seed_enrollment("COH-WL-IMM", learner, DEMO_NOW_TS)
        joins = [
            svc.join_waitlist(
                cohort_id="COH-WL-IMM", learner_id=f"IMM-W{i}",
                now_ts=DEMO_NOW_TS, idempotency_key=f"JOIN-IMM-W{i}",
            )
            for i in range(1, 4)
        ]
        _check(
            checks,
            "join_fifo_ordinals",
            [j["entry"]["queue_seq"] for j in joins] == [1, 2, 3],
            "W1/W2/W3 receive stable ordinals 1/2/3",
        )

        drop1 = svc.drop_enrollment(
            cohort_id="COH-WL-IMM", learner_id="IMM-A",
            now_ts=DEMO_NOW_TS + 10, idempotency_key="DROP-IMM-A-0001",
        )
        promo1 = drop1["promotion"] or {}
        _check(
            checks,
            "drop_immediate_promotes_head",
            drop1["ruling"] == "PROMOTED_NEXT"
            and promo1.get("learner_id") == "IMM-W1"
            and promo1.get("queue_seq") == 1
            and promo1.get("receipt_id") == "WPR-COH-WL-IMM-0001",
            f"ruling={drop1['ruling']} receipt={promo1.get('receipt_id')}",
        )
        _check(
            checks,
            "fused_drop_promotion_conserves_seats",
            drop1["cohort"]["remaining_seats"] == 0,
            f"remaining={drop1['cohort']['remaining_seats']} (drop +1 then promote -1)",
        )

        retry = svc.drop_enrollment(
            cohort_id="COH-WL-IMM", learner_id="IMM-A",
            now_ts=DEMO_NOW_TS + 999, idempotency_key="DROP-IMM-A-0001",
        )
        _check(
            checks,
            "same_number_retry_returns_original_receipt",
            retry["replayed"] is True
            and (retry["promotion"] or {}).get("receipt_id") == promo1.get("receipt_id")
            and len(svc.list_promotion_receipts("COH-WL-IMM")) == 1,
            "retry replays the original adjudication; no second promotion",
        )

        verify1 = svc.verify_receipt(promo1["receipt_id"]).to_dict()
        _check(
            checks,
            "promotion_receipt_verifiable",
            verify1["valid"],
            "; ".join(f"{c['check_name']}={c['passed']}" for c in verify1["checks"]),
        )

        revoke = svc.revoke_drop(
            cohort_id="COH-WL-IMM", learner_id="IMM-A",
            now_ts=DEMO_NOW_TS + 20, idempotency_key="REVOKE-IMM-A-0001",
        )
        waiting_after_revoke = [
            e["learner_id"]
            for e in revoke["queue"]["entries"]
            if e["status"] == "WAITING"
        ]
        _check(
            checks,
            "late_revoke_after_final_promotion_ruled",
            revoke["ruling"] == "PROMOTION_FINAL_REQUEUED_TAIL"
            and revoke["requeued_entry"]["learner_id"] == "IMM-A"
            and revoke["requeued_entry"]["queue_seq"] == 4,
            f"ruling={revoke['ruling']}",
        )
        _check(
            checks,
            "next_candidates_not_rewritten",
            waiting_after_revoke == ["IMM-W2", "IMM-W3", "IMM-A"],
            f"waiting order={waiting_after_revoke}",
        )
        verify_after = svc.verify_receipt(promo1["receipt_id"]).to_dict()
        _check(
            checks,
            "original_receipt_still_valid_after_revoke",
            verify_after["valid"],
            "the committed promotion is immutable",
        )
        timeline["immediate"] = {
            "drop": drop1["ruling"],
            "receipt": promo1["receipt_id"],
            "retry_replayed": retry["replayed"],
            "revoke": revoke["ruling"],
            "waiting_order": waiting_after_revoke,
            "verification": verify1,
        }

        # ---- Scenario B: hold-pending-confirmation policy -------------------
        db.upsert_cohort(
            _cohort_payload("COH-WL-HOLD", capacity=3, remaining=0), DEMO_NOW_TS
        )
        for learner in ("HLD-A", "HLD-B", "HLD-C"):
            svc.seed_enrollment("COH-WL-HOLD", learner, DEMO_NOW_TS)
        svc.join_waitlist(cohort_id="COH-WL-HOLD", learner_id="HLD-W1", now_ts=DEMO_NOW_TS)
        svc.join_waitlist(cohort_id="COH-WL-HOLD", learner_id="HLD-W2", now_ts=DEMO_NOW_TS)

        hold_drop = svc.drop_enrollment(
            cohort_id="COH-WL-HOLD", learner_id="HLD-A",
            now_ts=DEMO_NOW_TS + 5, policy_mode="HOLD_CONFIRM",
            idempotency_key="DROP-HOLD-A",
        )
        _check(
            checks,
            "hold_policy_parks_release_without_promotion",
            hold_drop["ruling"] == "HELD_PENDING_CONFIRM"
            and hold_drop["promotion"] is None
            and hold_drop["hold"]["status"] == "HELD",
            f"hold={hold_drop['hold']['hold_id']}",
        )

        hold_drop_b = svc.drop_enrollment(
            cohort_id="COH-WL-HOLD", learner_id="HLD-B",
            now_ts=DEMO_NOW_TS + 6, policy_mode="HOLD_CONFIRM",
            idempotency_key="DROP-HOLD-B",
        )
        hold_revoke_b = svc.revoke_drop(
            cohort_id="COH-WL-HOLD", learner_id="HLD-B",
            now_ts=DEMO_NOW_TS + 7, idempotency_key="REVOKE-HOLD-B",
        )
        _check(
            checks,
            "revoke_before_confirm_restores_enrollment",
            hold_revoke_b["ruling"] == "RESTORED_FROM_HOLD"
            and hold_revoke_b["cohort"]["remaining_seats"] == 1,
            "B's release reversed; A's hold seat remains in the free pool",
        )

        confirm = svc.confirm_hold(
            hold_id=hold_drop["hold"]["hold_id"],
            now_ts=DEMO_NOW_TS + 8, idempotency_key="CONFIRM-HOLD-A",
        )
        _check(
            checks,
            "confirm_hold_promotes_waitlist_head",
            confirm["ruling"] == "PROMOTED_AFTER_CONFIRM"
            and (confirm["promotion"] or {}).get("learner_id") == "HLD-W1",
            f"receipt={confirm['promotion']['receipt_id'] if confirm['promotion'] else None}",
        )
        confirm_retry = svc.confirm_hold(
            hold_id=hold_drop["hold"]["hold_id"],
            now_ts=DEMO_NOW_TS + 9, idempotency_key="CONFIRM-HOLD-A",
        )
        _check(
            checks,
            "confirm_retry_is_idempotent",
            confirm_retry["replayed"] is True
            and (confirm_retry["promotion"] or {}).get("receipt_id")
            == (confirm["promotion"] or {}).get("receipt_id"),
            "same confirm number returns the original promotion receipt",
        )
        hold_verify = svc.verify_cohort_receipts("COH-WL-HOLD")
        _check(checks, "hold_cohort_receipts_verify", hold_verify["all_valid"], "")
        timeline["hold"] = {
            "held_drop": hold_drop["ruling"],
            "revoked_second_drop": hold_revoke_b["ruling"],
            "confirm": confirm["ruling"],
            "confirm_retry_replayed": confirm_retry["replayed"],
            "verification_all_valid": hold_verify["all_valid"],
        }

        # ---- Scenario C: closed / cancelled cohorts never promote ----------
        db.upsert_cohort(
            _cohort_payload(
                "COH-WL-CLOSED", capacity=2, remaining=0, close_offset=-10
            ),
            DEMO_NOW_TS,
        )
        svc.seed_enrollment("COH-WL-CLOSED", "CLOSED-A", DEMO_NOW_TS)
        join_blocked = False
        try:
            svc.join_waitlist(
                cohort_id="COH-WL-CLOSED", learner_id="CLOSED-W1", now_ts=DEMO_NOW_TS
            )
        except Exception:
            join_blocked = True
        closed_drop = svc.drop_enrollment(
            cohort_id="COH-WL-CLOSED", learner_id="CLOSED-A",
            now_ts=DEMO_NOW_TS, idempotency_key="DROP-CLOSED-A",
        )
        _check(
            checks,
            "deadline_closed_cohort_no_promotion",
            join_blocked
            and closed_drop["ruling"] == "BLOCKED_CLOSED"
            and closed_drop["promotion"] is None,
            f"join_blocked={join_blocked} ruling={closed_drop['ruling']}",
        )

        db.upsert_cohort(
            _cohort_payload("COH-WL-STOPPED", capacity=2, remaining=0), DEMO_NOW_TS
        )
        svc.set_cohort_status(
            cohort_id="COH-WL-STOPPED", cohort_status="CANCELLED", now_ts=DEMO_NOW_TS
        )
        svc.seed_enrollment("COH-WL-STOPPED", "STOP-A", DEMO_NOW_TS)
        stopped_drop = svc.drop_enrollment(
            cohort_id="COH-WL-STOPPED", learner_id="STOP-A",
            now_ts=DEMO_NOW_TS, idempotency_key="DROP-STOP-A",
        )
        _check(
            checks,
            "cancelled_cohort_no_promotion",
            stopped_drop["ruling"] == "BLOCKED_CLOSED"
            and stopped_drop["promotion"] is None
            and "cancelled" in stopped_drop["gate_reason"],
            stopped_drop["gate_reason"],
        )
        timeline["gating"] = {
            "closed_drop": closed_drop["ruling"],
            "cancelled_drop": stopped_drop["ruling"],
        }

        # ---- Scenario D: concurrent claim over a single released seat ------
        db.upsert_cohort(
            _cohort_payload("COH-WL-RACE", capacity=20, remaining=1), DEMO_NOW_TS
        )
        for i in range(12):
            svc.join_waitlist(
                cohort_id="COH-WL-RACE", learner_id=f"RACE-Q{i}", now_ts=DEMO_NOW_TS
            )
        race_results: list[dict[str, Any]] = []
        race_errors: list[str] = []
        barrier = threading.Barrier(16)

        def _race_worker() -> None:
            barrier.wait()
            try:
                race_results.append(
                    svc.promote_next("COH-WL-RACE", now_ts=DEMO_NOW_TS + 1)
                )
            except Exception as exc:  # pragma: no cover - recorded for the report
                race_errors.append(repr(exc))

        threads = [threading.Thread(target=_race_worker) for _ in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        race_receipts = [p for r in race_results for p in r.get("promotions", [])]
        race_snapshot = svc.queue_snapshot("COH-WL-RACE", DEMO_NOW_TS + 2)
        _check(
            checks,
            "concurrent_same_seat_promoted_once",
            not race_errors
            and len(race_receipts) == 1
            and len({p["receipt_id"] for p in race_receipts}) == 1
            and race_snapshot["remaining_seats"] == 0
            and race_snapshot["promoted_count"] == 1,
            f"receipts={len(race_receipts)} errors={race_errors}",
        )
        timeline["concurrency"] = {
            "contenders": 16,
            "receipts_issued": len(race_receipts),
            "remaining_seats": race_snapshot["remaining_seats"],
            "promoted_learner": (
                race_receipts[0]["learner_id"] if race_receipts else None
            ),
        }

        all_receipts = db and svc.list_promotion_receipts(limit=1000)
        verification_all = {
            r["receipt_id"]: svc.verify_receipt(r["receipt_id"]).valid for r in all_receipts
        }
        _check(
            checks,
            "all_demo_receipts_verify",
            all(verification_all.values()),
            json_dumps_compact(verification_all),
        )

        report = {
            "mode": "waitlist_demo",
            "db_path": str(resolved_db),
            "reference_now_ts": DEMO_NOW_TS,
            "ok": all(c["passed"] for c in checks),
            "checks": checks,
            "timeline": timeline,
            "promotion_receipt_count": len(all_receipts),
            "ledger_health": db.health_snapshot(),
        }
        return report
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()


def json_dumps_compact(payload: Any) -> str:
    import json

    return json.dumps(payload, ensure_ascii=False, sort_keys=True)
