"""Background worker process: `python -m app.worker <command>`.

  run [--once]                  process jobs (--once: everything due, then exit)
  enqueue [--month YYYY-MM]     queue rollups for a closed month (default: last)
  status                        list jobs, one JSON object per line
  rollups [--month YYYY-MM]     stored totals of ALL tenants for a month (default: last)
  alerts                        list failure alerts, one JSON object per line
"""

import argparse
import json
import logging
import sys
import time
import uuid
from datetime import date, datetime

from sqlalchemy.exc import SQLAlchemyError

from app.jobs.config import worker_settings
from app.jobs.service import JobService, PermanentJobError, error_category, previous_month
from app.services import utc_now

logger = logging.getLogger("meterflow.worker")

# How often a continuously running worker queues last month's missing jobs.
SCHEDULE_EVERY_SECONDS = 60


def _month(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m").date()
    except ValueError:
        raise argparse.ArgumentTypeError("expected YYYY-MM")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.worker")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--once", action="store_true")
    enqueue = commands.add_parser("enqueue")
    enqueue.add_argument("--month", type=_month)
    enqueue.add_argument("--tenant", type=uuid.UUID)
    commands.add_parser("status")
    rollups = commands.add_parser("rollups")
    rollups.add_argument("--month", type=_month)
    commands.add_parser("alerts")
    return parser


def schedule_last_month(service: JobService) -> None:
    """Queue the missing jobs. A database error here must not stop queued ones."""
    try:
        added = service.enqueue(previous_month(utc_now()))
    except SQLAlchemyError as exc:
        # enqueue has closed, and so rolled back, its session.
        logger.error(
            "worker_schedule_error type=%s category=%s", type(exc).__name__, error_category(exc)
        )
        return
    if added:
        logger.info("jobs_scheduled count=%s", added)


def run_forever(service: JobService) -> None:
    next_schedule = 0.0
    while True:
        if time.monotonic() >= next_schedule:
            schedule_last_month(service)
            # Also after a failure, so a broken scheduler is not retried every poll.
            next_schedule = time.monotonic() + SCHEDULE_EVERY_SECONDS
        try:
            if service.run_next():
                continue
        except SQLAlchemyError as exc:
            # The database is unavailable or refused a bookkeeping query. Any
            # claimed job is recovered when its lease expires.
            logger.error("worker_database_error type=%s", type(exc).__name__)
        time.sleep(worker_settings.worker_poll_seconds)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr
    )
    service = JobService(
        max_attempts=worker_settings.worker_max_attempts,
        retry_base_seconds=worker_settings.worker_retry_base_seconds,
        lease_seconds=worker_settings.worker_lease_seconds,
    )
    if args.command == "enqueue":
        month = args.month or previous_month(utc_now())
        try:
            added = service.enqueue(month, args.tenant)
        except PermanentJobError as exc:
            logger.error("enqueue_rejected category=%s month=%s", exc.category, f"{month:%Y-%m}")
            return 2
        print(json.dumps({"month": f"{month:%Y-%m}", "enqueued": added}))
    elif args.command in ("status", "alerts", "rollups"):
        if args.command == "rollups":
            rows = service.rollups(args.month or previous_month(utc_now()))
        else:
            rows = service.jobs() if args.command == "status" else service.alerts()
        for row in rows:
            print(json.dumps(dict(row), default=str))
    elif args.once:
        processed = 0
        while service.run_next():
            processed += 1
        logger.info("worker_idle processed=%s", processed)
    else:
        logger.info("worker_started")
        try:
            run_forever(service)
        except KeyboardInterrupt:
            logger.info("worker_stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
