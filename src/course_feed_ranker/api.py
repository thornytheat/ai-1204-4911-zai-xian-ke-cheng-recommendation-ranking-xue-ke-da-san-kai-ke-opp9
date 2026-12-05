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

ROUTE_TABLE: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Service and SQLite WAL ledger health"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP routes"},
    {"method": "GET", "path": "/api/v1/cohorts", "summary": "List cohort seat inventory and windows"},
    {"method": "GET", "path": "/api/v1/receipts", "summary": "List persisted ranking audit receipts"},
    {"method": "POST", "path": "/api/v1/rank", "summary": "Execute end-to-end course ranking pipeline"},
    {"method": "POST", "path": "/api/v1/calibrate", "summary": "Fit completion temperature and report ECE"},
    {"method": "POST", "path": "/api/v1/cohorts/seats", "summary": "Update cohort remaining seats with version check"},
]


class CourseRankerApp:
    """Testable pure request dispatcher backing the HTTP server."""

    def __init__(self, service: CourseRankReceiptService) -> None:
        self.service = service

    def dispatch(
        self,
        method: str,
        raw_path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        verb = method.upper()
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        body = payload if isinstance(payload, dict) else {}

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
            try:
                updated, ledger_ver = self.service.fatigue_guard.adjust_cohort_seats(
                    cohort_id=str(cohort_id),
                    delta_seats=int(body["delta_seats"]),
                    now_ts=int(body.get("now_ts", 1796376000)),
                    expected_version=(
                        int(body["expected_version"]) if "expected_version" in body else None
                    ),
                )
            except KeyError as exc:
                return HTTPStatus.NOT_FOUND, {"error": str(exc)}
            except (LedgerConflictError, ValueError) as exc:
                return HTTPStatus.CONFLICT, {"error": str(exc)}
            return HTTPStatus.OK, {
                "ledger_version": ledger_ver,
                "cohort": updated.to_dict(),
            }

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
) -> tuple[int, dict[str, Any]]:
    """Pure dispatch entrypoint suitable for direct unit/integration calls without sockets."""
    target_app = app or get_default_app()
    return target_app.dispatch(method=method, raw_path=path, payload=payload)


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
            status, result = app.dispatch("POST", self.path, payload)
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
