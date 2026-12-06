"""Pure stdlib ThreadingHTTPServer API and pure dispatch router for course_feed_ranker."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from course_feed_ranker.cli import bootstrap_service
from course_feed_ranker.core.cohort_ledger_db import LedgerConflictError
from course_feed_ranker.course_rank_receipt.contracts import CourseRankRequest
from course_feed_ranker.course_rank_receipt.service import CourseRankReceiptService
from course_feed_ranker.waitlist_promotion.service import (
    IdempotencyKeyConflictError,
    WaitlistClosedError,
    WaitlistConflictError,
    WaitlistError,
    WaitlistFullError,
    WaitlistNotFoundError,
    WaitlistValidationError,
)

ROUTE_TABLE: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Service and SQLite WAL ledger health"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP routes"},
    {"method": "GET", "path": "/api/v1/cohorts", "summary": "List cohort seat inventory and windows"},
    {"method": "GET", "path": "/api/v1/receipts", "summary": "List persisted ranking audit receipts"},
    {"method": "POST", "path": "/api/v1/rank", "summary": "Execute end-to-end course ranking pipeline"},
    {"method": "POST", "path": "/api/v1/calibrate", "summary": "Fit completion temperature and report ECE"},
    {"method": "POST", "path": "/api/v1/cohorts/seats", "summary": "Update cohort remaining seats with version check and trigger waitlist promotion"},
    {"method": "POST", "path": "/api/v1/cohorts/status", "summary": "Set cohort lifecycle status (OPEN/FULL/CANCELLED/STOPPED)"},
    {"method": "GET", "path": "/api/v1/waitlist", "summary": "Snapshot a cohort FIFO waitlist queue"},
    {"method": "POST", "path": "/api/v1/waitlist/join", "summary": "Join a cohort waitlist at the FIFO tail"},
    {"method": "POST", "path": "/api/v1/waitlist/cancel", "summary": "Cancel an active waitlist entry"},
    {"method": "POST", "path": "/api/v1/waitlist/enroll", "summary": "Directly occupy a free seat (remaining-seat entry)"},
    {"method": "POST", "path": "/api/v1/waitlist/drop", "summary": "Drop enrollment, release seat and adjudicate waitlist promotion"},
    {"method": "POST", "path": "/api/v1/waitlist/drop-revoke", "summary": "Adjudicate a late cancellation of a drop"},
    {"method": "POST", "path": "/api/v1/waitlist/hold/confirm", "summary": "Confirm a held release and promote the FIFO head"},
    {"method": "POST", "path": "/api/v1/waitlist/hold/cancel", "summary": "Cancel a held release and restore the enrollment"},
    {"method": "POST", "path": "/api/v1/waitlist/holds/expire", "summary": "Sweep expired confirmation holds (promote or release per policy)"},
    {"method": "POST", "path": "/api/v1/waitlist/promote", "summary": "Run a FIFO promotion cycle against free seats"},
    {"method": "POST", "path": "/api/v1/waitlist/seat-entry", "summary": "Atomically adjust seats and run waitlist promotion in one transaction"},
    {"method": "GET", "path": "/api/v1/waitlist/receipts", "summary": "List hash-chained promotion receipts"},
    {"method": "GET", "path": "/api/v1/waitlist/receipts/verify", "summary": "Verify one promotion receipt hash chain and ledger state"},
    {"method": "GET", "path": "/api/v1/waitlist/events", "summary": "List seat release / transfer adjudication events"},
    {"method": "GET", "path": "/api/v1/waitlist/holds", "summary": "List pending-confirmation release holds"},
]


class CourseRankerApp:
    """Testable pure request dispatcher backing the HTTP server."""

    def __init__(self, service: CourseRankReceiptService) -> None:
        self.service = service

    @staticmethod
    def _idem_key(body: dict[str, Any], headers: Any = None) -> str | None:
        key = (
            body.get("idempotency_key")
            or body.get("idem_key")
            or body.get("client_token")
            or body.get("request_id")
            or body.get("biz_no")
        )
        if not key and headers is not None:
            try:
                key = headers.get("Idempotency-Key") or headers.get("idempotency-key")
            except AttributeError:
                key = None
        return str(key) if key else None

    @staticmethod
    def _waitlist_error(exc: Exception) -> tuple[HTTPStatus, dict[str, Any]]:
        if isinstance(exc, WaitlistNotFoundError) or isinstance(exc, KeyError):
            return HTTPStatus.NOT_FOUND, {"error": f"waitlist_not_found: {exc}"}
        if isinstance(exc, IdempotencyKeyConflictError):
            return HTTPStatus.CONFLICT, {"error": f"idempotency_key_conflict: {exc}"}
        if isinstance(exc, (WaitlistClosedError, WaitlistFullError, WaitlistConflictError, LedgerConflictError)):
            return HTTPStatus.CONFLICT, {"error": f"waitlist_conflict: {exc}"}
        if isinstance(exc, (WaitlistValidationError, ValueError)):
            return HTTPStatus.BAD_REQUEST, {"error": f"invalid_waitlist_request: {exc}"}
        if isinstance(exc, WaitlistError):
            return HTTPStatus.CONFLICT, {"error": f"waitlist_error: {exc}"}
        return HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"internal_error: {exc}"}

    def dispatch(
        self,
        method: str,
        raw_path: str,
        payload: dict[str, Any] | None = None,
        headers: Any = None,
    ) -> tuple[int, dict[str, Any]]:
        verb = method.upper()
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        body = payload if isinstance(payload, dict) else {}
        wl = self.service.waitlist

        if verb == "GET" and path == "/healthz":
            return HTTPStatus.OK, {
                "status": "ok",
                "service": "course_feed_ranker",
                "policy_version": self.service.policy.get("policy_version"),
                "active_temperature": round(self.service.calibrator.active_temperature, 6),
                "ledger": self.service.ledger_db.health_snapshot(),
            }

        if verb == "GET" and path == "/routes":
            return HTTPStatus.OK, {"routes": ROUTE_TABLE}

        if verb == "GET" and path == "/api/v1/cohorts":
            ids_param = query.get("ids")
            cohort_ids = ids_param[0].split(",") if ids_param and ids_param[0] else None
            records = self.service.ledger_db.list_cohorts(cohort_ids)
            return HTTPStatus.OK, {
                "ledger_version": self.service.ledger_db.get_ledger_version(),
                "count": len(records),
                "cohorts": [r.to_dict() for r in records],
            }

        if verb == "GET" and path == "/api/v1/receipts":
            limit = int(query.get("limit", ["20"])[0])
            items = self.service.list_recent_receipts(limit=limit)
            return HTTPStatus.OK, {"count": len(items), "receipts": items}

        if verb == "POST" and path == "/api/v1/rank":
            try:
                req = CourseRankRequest.from_dict(body)
            except (KeyError, TypeError, ValueError) as exc:
                return HTTPStatus.BAD_REQUEST, {"error": f"invalid_rank_request: {exc}"}
            receipt = self.service.execute_ranking_request(
                req, record_exposures=bool(body.get("record_exposures", True))
            )
            return HTTPStatus.OK, {"receipt": receipt.to_dict()}

        if verb == "POST" and path == "/api/v1/calibrate":
            pairs = body.get("calibration_pairs")
            if not isinstance(pairs, list):
                return HTTPStatus.BAD_REQUEST, {"error": "calibration_pairs list is required"}
            report = self.service.calibrate_from_pairs(pairs)
            return HTTPStatus.OK, {"calibration_report": report}

        if verb == "POST" and path == "/api/v1/cohorts/seats":
            cohort_id = body.get("cohort_id")
            if not cohort_id or "delta_seats" not in body:
                return HTTPStatus.BAD_REQUEST, {"error": "cohort_id and delta_seats are required"}
            now_ts = int(body.get("now_ts", 1796376000))
            try:
                updated, ledger_ver = self.service.fatigue_guard.adjust_cohort_seats(
                    cohort_id=str(cohort_id),
                    delta_seats=int(body["delta_seats"]),
                    now_ts=now_ts,
                    expected_version=(
                        int(body["expected_version"]) if "expected_version" in body else None
                    ),
                )
            except KeyError as exc:
                return HTTPStatus.NOT_FOUND, {"error": str(exc)}
            except (LedgerConflictError, ValueError) as exc:
                return HTTPStatus.CONFLICT, {"error": str(exc)}
            # 余座入口补位：席位库存变更后立即对现有候补执行 FIFO 递补，
            # 每个递补结果都是独立可核验回执；幂等键随请求透传（若提供）。
            promotion_cycle = None
            if bool(body.get("trigger_waitlist_promotion", True)):
                try:
                    promotion_cycle = wl.run_promotion_cycle(
                        cohort_id=str(cohort_id),
                        now_ts=now_ts,
                        max_promotions=(
                            int(body["max_promotions"]) if "max_promotions" in body else None
                        ),
                        idempotency_key=self._idem_key(body, headers),
                        source_kind="SEAT_ADJUSTMENT",
                    )
                except WaitlistError as exc:
                    return self._waitlist_error(exc)
            return HTTPStatus.OK, {
                "ledger_version": ledger_ver,
                "cohort": updated.to_dict(),
                "waitlist_promotion": promotion_cycle,
            }

        if verb == "POST" and path == "/api/v1/cohorts/status":
            if not body.get("cohort_id") or not body.get("cohort_status"):
                return HTTPStatus.BAD_REQUEST, {
                    "error": "cohort_id and cohort_status are required"
                }
            try:
                result = wl.set_cohort_status(
                    cohort_id=str(body["cohort_id"]),
                    cohort_status=str(body["cohort_status"]),
                    now_ts=int(body.get("now_ts", 1796376000)),
                    expected_version=(
                        int(body["expected_version"]) if "expected_version" in body else None
                    ),
                    idempotency_key=self._idem_key(body, headers),
                )
            except (KeyError, WaitlistError, LedgerConflictError, ValueError) as exc:
                return self._waitlist_error(exc)
            return HTTPStatus.OK, {"cohort_status_result": result}

        # ------------------------------------------------- waitlist subsystem

        if verb == "GET" and path == "/api/v1/waitlist":
            cohort_id = query.get("cohort_id", [None])[0]
            if not cohort_id:
                return HTTPStatus.BAD_REQUEST, {"error": "cohort_id query parameter is required"}
            now_ts = int(query.get("now_ts", ["1796376000"])[0])
            try:
                snapshot = wl.queue_snapshot(str(cohort_id), now_ts=now_ts)
            except (KeyError, WaitlistError, ValueError) as exc:
                return self._waitlist_error(exc)
            return HTTPStatus.OK, snapshot

        if verb == "GET" and path == "/api/v1/waitlist/receipts":
            cohort_id = query.get("cohort_id", [None])[0]
            limit = int(query.get("limit", ["50"])[0])
            receipts = wl.list_promotion_receipts(
                cohort_id=str(cohort_id) if cohort_id else None, limit=limit
            )
            return HTTPStatus.OK, {"count": len(receipts), "receipts": receipts}

        if verb == "GET" and (
            path == "/api/v1/waitlist/receipts/verify"
            or path.startswith("/api/v1/waitlist/receipts/") and path.endswith("/verify")
        ):
            receipt_id = query.get("receipt_id", [None])[0]
            if not receipt_id and path.startswith("/api/v1/waitlist/receipts/"):
                tail = path[len("/api/v1/waitlist/receipts/"):]
                receipt_id = tail[: -len("/verify")] if tail.endswith("/verify") else tail
            if not receipt_id:
                return HTTPStatus.BAD_REQUEST, {"error": "receipt_id is required"}
            report = wl.verify_receipt(str(receipt_id)).to_dict()
            return HTTPStatus.OK if report["valid"] else HTTPStatus.UNPROCESSABLE_ENTITY, report

        if verb == "GET" and path == "/api/v1/waitlist/events":
            cohort_id = query.get("cohort_id", [None])[0]
            limit = int(query.get("limit", ["100"])[0])
            events = wl.list_release_events(
                cohort_id=str(cohort_id) if cohort_id else None, limit=limit
            )
            return HTTPStatus.OK, {"count": len(events), "events": events}

        if verb == "GET" and path == "/api/v1/waitlist/holds":
            cohort_id = query.get("cohort_id", [None])[0]
            status = query.get("status", [None])[0]
            limit = int(query.get("limit", ["100"])[0])
            holds = wl.list_holds(
                cohort_id=str(cohort_id) if cohort_id else None,
                status=str(status) if status else None,
                limit=limit,
            )
            return HTTPStatus.OK, {"count": len(holds), "holds": holds}

        if verb == "POST" and path == "/api/v1/waitlist/join":
            if not body.get("cohort_id") or not body.get("learner_id"):
                return HTTPStatus.BAD_REQUEST, {"error": "cohort_id and learner_id are required"}
            try:
                result = wl.join_waitlist(
                    cohort_id=str(body["cohort_id"]),
                    learner_id=str(body["learner_id"]),
                    now_ts=int(body["now_ts"]) if body.get("now_ts") is not None else None,
                    idempotency_key=self._idem_key(body, headers),
                )
            except (KeyError, WaitlistError, ValueError) as exc:
                return self._waitlist_error(exc)
            return HTTPStatus.OK, {"waitlist_join": result}

        if verb == "POST" and path == "/api/v1/waitlist/cancel":
            if not body.get("cohort_id") or not body.get("learner_id"):
                return HTTPStatus.BAD_REQUEST, {"error": "cohort_id and learner_id are required"}
            try:
                result = wl.cancel_waitlist_entry(
                    cohort_id=str(body["cohort_id"]),
                    learner_id=str(body["learner_id"]),
                    now_ts=int(body["now_ts"]) if body.get("now_ts") is not None else None,
                    idempotency_key=self._idem_key(body, headers),
                )
            except (KeyError, WaitlistError, ValueError) as exc:
                return self._waitlist_error(exc)
            return HTTPStatus.OK, {"waitlist_cancel": result}

        if verb == "POST" and path == "/api/v1/waitlist/enroll":
            if not body.get("cohort_id") or not body.get("learner_id"):
                return HTTPStatus.BAD_REQUEST, {"error": "cohort_id and learner_id are required"}
            try:
                result = wl.enroll_direct(
                    cohort_id=str(body["cohort_id"]),
                    learner_id=str(body["learner_id"]),
                    now_ts=int(body["now_ts"]) if body.get("now_ts") is not None else None,
                    idempotency_key=self._idem_key(body, headers),
                )
            except (KeyError, WaitlistError, ValueError) as exc:
                return self._waitlist_error(exc)
            return HTTPStatus.OK, {"enrollment": result}

        if verb == "POST" and path == "/api/v1/waitlist/drop":
            if not body.get("cohort_id") or (
                not body.get("learner_id") and not body.get("enrollment_id")
            ):
                return HTTPStatus.BAD_REQUEST, {
                    "error": "cohort_id and learner_id (or enrollment_id) are required"
                }
            try:
                result = wl.drop_enrollment(
                    cohort_id=str(body["cohort_id"]),
                    learner_id=str(body["learner_id"]) if body.get("learner_id") else None,
                    enrollment_id=str(body["enrollment_id"]) if body.get("enrollment_id") else None,
                    now_ts=int(body["now_ts"]) if body.get("now_ts") is not None else None,
                    idempotency_key=self._idem_key(body, headers),
                    policy_mode=str(body["policy_mode"]) if body.get("policy_mode") else None,
                    reason=body.get("reason"),
                )
            except (KeyError, WaitlistError, LedgerConflictError, ValueError) as exc:
                return self._waitlist_error(exc)
            return HTTPStatus.OK, {"drop_adjudication": result}

        if verb == "POST" and path == "/api/v1/waitlist/drop-revoke":
            if not body.get("cohort_id") or (
                not body.get("learner_id")
                and not body.get("release_id")
                and not body.get("enrollment_id")
            ):
                return HTTPStatus.BAD_REQUEST, {
                    "error": "cohort_id and learner_id/release_id/enrollment_id are required"
                }
            try:
                result = wl.revoke_drop(
                    cohort_id=str(body["cohort_id"]),
                    learner_id=str(body["learner_id"]) if body.get("learner_id") else None,
                    release_id=str(body["release_id"]) if body.get("release_id") else None,
                    enrollment_id=str(body["enrollment_id"]) if body.get("enrollment_id") else None,
                    now_ts=int(body["now_ts"]) if body.get("now_ts") is not None else None,
                    idempotency_key=self._idem_key(body, headers),
                )
            except (KeyError, WaitlistError, LedgerConflictError, ValueError) as exc:
                return self._waitlist_error(exc)
            return HTTPStatus.OK, {"drop_revocation": result}

        if verb == "POST" and path == "/api/v1/waitlist/hold/confirm":
            if not body.get("hold_id") and not body.get("release_id"):
                return HTTPStatus.BAD_REQUEST, {"error": "hold_id or release_id is required"}
            try:
                result = wl.confirm_hold(
                    hold_id=str(body["hold_id"]) if body.get("hold_id") else None,
                    release_id=str(body["release_id"]) if body.get("release_id") else None,
                    now_ts=int(body["now_ts"]) if body.get("now_ts") is not None else None,
                    idempotency_key=self._idem_key(body, headers),
                )
            except (KeyError, WaitlistError, ValueError) as exc:
                return self._waitlist_error(exc)
            return HTTPStatus.OK, {"hold_confirmation": result}

        if verb == "POST" and path == "/api/v1/waitlist/hold/cancel":
            if not body.get("hold_id"):
                return HTTPStatus.BAD_REQUEST, {"error": "hold_id is required"}
            try:
                result = wl.cancel_hold(
                    hold_id=str(body["hold_id"]),
                    now_ts=int(body["now_ts"]) if body.get("now_ts") is not None else None,
                    idempotency_key=self._idem_key(body, headers),
                )
            except (KeyError, WaitlistError, ValueError) as exc:
                return self._waitlist_error(exc)
            return HTTPStatus.OK, {"hold_cancellation": result}

        if verb == "POST" and path == "/api/v1/waitlist/holds/expire":
            try:
                result = wl.expire_holds(
                    now_ts=int(body["now_ts"]) if body.get("now_ts") is not None else None,
                    cohort_id=str(body["cohort_id"]) if body.get("cohort_id") else None,
                    limit=int(body["limit"]) if body.get("limit") is not None else 100,
                )
            except (KeyError, WaitlistError, ValueError) as exc:
                return self._waitlist_error(exc)
            return HTTPStatus.OK, {"hold_expiry_sweep": result}

        if verb == "POST" and path == "/api/v1/waitlist/promote":
            if not body.get("cohort_id"):
                return HTTPStatus.BAD_REQUEST, {"error": "cohort_id is required"}
            try:
                result = wl.run_promotion_cycle(
                    cohort_id=str(body["cohort_id"]),
                    now_ts=int(body["now_ts"]) if body.get("now_ts") is not None else None,
                    max_promotions=(
                        int(body["max_promotions"]) if body.get("max_promotions") is not None else None
                    ),
                    idempotency_key=self._idem_key(body, headers),
                    source_kind=str(body.get("source_kind") or "PROMOTION_CYCLE"),
                    source_release_id=(
                        str(body["source_release_id"]) if body.get("source_release_id") else None
                    ),
                )
            except (KeyError, WaitlistError, ValueError) as exc:
                return self._waitlist_error(exc)
            return HTTPStatus.OK, {"promotion_cycle": result}

        if verb == "POST" and path == "/api/v1/waitlist/seat-entry":
            if not body.get("cohort_id") or "delta_seats" not in body:
                return HTTPStatus.BAD_REQUEST, {"error": "cohort_id and delta_seats are required"}
            try:
                result = wl.seat_entry(
                    cohort_id=str(body["cohort_id"]),
                    delta_seats=int(body["delta_seats"]),
                    now_ts=int(body["now_ts"]) if body.get("now_ts") is not None else None,
                    idempotency_key=self._idem_key(body, headers),
                    expected_version=(
                        int(body["expected_version"]) if "expected_version" in body else None
                    ),
                    trigger_promotion=(
                        bool(body["trigger_promotion"]) if "trigger_promotion" in body else None
                    ),
                    max_promotions=(
                        int(body["max_promotions"]) if body.get("max_promotions") is not None else None
                    ),
                )
            except (KeyError, WaitlistError, LedgerConflictError, ValueError) as exc:
                return self._waitlist_error(exc)
            return HTTPStatus.OK, {"seat_entry": result}

        return HTTPStatus.NOT_FOUND, {"error": f"route_not_found: {verb} {path}"}


_DEFAULT_APP: CourseRankerApp | None = None


def get_default_app() -> CourseRankerApp:
    global _DEFAULT_APP
    if _DEFAULT_APP is None:
        default_dir = Path(tempfile.gettempdir()) / "course_feed_ranker_runtime"
        db_path = os.environ.get("COURSE_RANKER_DB") or str(default_dir / "ledger.sqlite3")
        rcpt_dir = os.environ.get("COURSE_RANKER_RECEIPT_DIR") or str(default_dir / "receipts")
        service = bootstrap_service(db_path=db_path, receipt_dir=rcpt_dir, seed_sample=True)
        _DEFAULT_APP = CourseRankerApp(service)
    return _DEFAULT_APP


def dispatch(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    app: CourseRankerApp | None = None,
    headers: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Pure dispatch entrypoint suitable for direct unit/integration calls without sockets."""
    target_app = app or get_default_app()
    return target_app.dispatch(method=method, raw_path=path, payload=payload, headers=headers)


def create_http_server(
    host: str,
    port: int,
    app: CourseRankerApp,
) -> ThreadingHTTPServer:
    class _RequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status_code))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            status, result = app.dispatch("GET", self.path, None)
            self._send_json(status, result)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid_json: {exc}"})
                return
            status, result = app.dispatch("POST", self.path, payload, headers=self.headers)
            self._send_json(status, result)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, int(port)), _RequestHandler)


def main() -> int:
    host = os.environ.get("COURSE_RANKER_HOST", "0.0.0.0")
    port = int(os.environ.get("COURSE_RANKER_PORT", "8000"))
    app = get_default_app()
    server = create_http_server(host, port, app)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
