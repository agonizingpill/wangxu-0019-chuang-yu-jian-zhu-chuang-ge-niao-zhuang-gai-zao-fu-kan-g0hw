"""Nightly resumable backfill of pane screenings.

Examples (run from the ``backend/`` directory with the service environment):

    python -m scripts.backfill_screenings                         # 120-item plan
    python -m scripts.backfill_screenings --limit 30              # partial pass
    python -m scripts.backfill_screenings                         # resume the rest
    python -m scripts.backfill_screenings --pane LAN-N03 --count 120
    python -m scripts.backfill_screenings --pane LAN-N03 \
        --minutes 60,720,1800,3600

The ledger makes every pass resumable: interrupted items are retried and
completed items are never inserted twice.
"""
import argparse
import json
import signal
import threading

from core.bootstrap import migrate
from domain.backfill import DEFAULT_BATCH, DEFAULT_COUNT, run_backfill


def _parse_minutes(value):
    if not value:
        return None
    return [int(part) for part in value.split(",") if part.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Resumable nightly pane-screening backfill")
    parser.add_argument("--batch", default=DEFAULT_BATCH, help="stable ledger batch name")
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT, help="plan size (default: 120)")
    parser.add_argument("--pane", action="append", default=None, help="restrict plan to pane code (repeatable)")
    parser.add_argument("--minutes", default=None, help="comma-separated durations, e.g. 60,720,1800,3600")
    parser.add_argument("--limit", type=int, default=None, help="process at most N pending items this pass")
    args = parser.parse_args(argv)

    stop_event = threading.Event()

    def _request_stop(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGINT, _request_stop)
    signal.signal(signal.SIGTERM, _request_stop)

    migrate()
    stats = run_backfill(
        batch=args.batch,
        count=args.count,
        pane_codes=args.pane,
        minutes=_parse_minutes(args.minutes),
        limit=args.limit,
        stop_event=stop_event,
        on_progress=lambda current, key, status: print(
            f"[{current['processed']}] {status} {key} "
            f"(done={current['done']} failed={current['failed']})",
            flush=True,
        ),
    )
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    if stats["failed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
