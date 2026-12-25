"""Background worker process: `python -m app.worker <command>`.

  run [--once]                  process jobs (--once: everything due, then exit)
  enqueue [--month YYYY-MM]     queue rollups for a closed month (default: last)
  status                        list jobs, one JSON object per line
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

from app.config import settings
from app.jobs.service import JobService, PermanentJobError, previous_month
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
    commands.add_parser("alerts")
    return parser


def run_forever(service: JobService) -> None:
    next_schedule = 0.0
    while True:
        try:
            if time.monotonic() >= next_schedule:
                added = service.enqueue(previous_month(utc_now()))
                if added:
                    logger.info("jobs_scheduled count=%s", added)
                next_schedule = time.monotonic() + SCHEDULE_EVERY_SECONDS
            if service.run_next():
                continue
        except SQLAlchemyError as exc:
            # The database is unavailable or refused a bookkeeping query. Any
            # claimed job is recovered when its lease expires.
            logger.error("worker_database_error type=%s", type(exc).__name__)
        time.sleep(settings.worker_poll_seconds)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr
    )
    service = JobService(
        max_attempts=settings.worker_max_attempts,
        retry_base_seconds=settings.worker_retry_base_seconds,
        lease_seconds=settings.worker_lease_seconds,
    )
    if args.command == "enqueue":
        month = args.month or previous_month(utc_now())
        try:
            added = service.enqueue(month, args.tenant)
        except PermanentJobError as exc:
            logger.error("enqueue_rejected category=%s month=%s", exc.category, f"{month:%Y-%m}")
            return 2
        print(json.dumps({"month": f"{month:%Y-%m}", "enqueued": added}))
    elif args.command in ("status", "alerts"):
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
