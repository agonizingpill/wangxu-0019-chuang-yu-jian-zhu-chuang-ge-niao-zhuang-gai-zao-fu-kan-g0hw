"""Resumable, retry-safe nightly backfill of pane screenings.

The 120-item work plan is deterministic and mirrored in the
``screening_backfill_items`` ledger. Every item is processed through the
same :func:`domain.screenings.calculate` entry as the API worker, reusing a
single fitted rate model for the cohort and one database connection. Each
item is committed atomically with its screening row and sample links;
re-running the command resumes unfinished items and never duplicates a
completed one.
"""
from __future__ import annotations

import threading
import time

import psycopg
from psycopg.rows import dict_row

from core.config import DATABASE_URL
from core.errors import DomainError
from domain.references import cohort
from domain.risk_model import fit_rate_model
from domain.screenings import calculate

DEFAULT_BATCH = "nightly-120"
DEFAULT_COUNT = 120
MIN_EFFORT_MINUTES = 60
MAX_EFFORT_MINUTES = 3600


def duration_grid(count, lo=MIN_EFFORT_MINUTES, hi=MAX_EFFORT_MINUTES):
    """Evenly spaced integer durations in ``[lo, hi]`` with both endpoints."""
    if count <= 0:
        return []
    if count == 1:
        return [int(hi)]
    span = hi - lo
    return [int(lo + (span * index) // (count - 1)) for index in range(count)]


def build_plan(panes, count=DEFAULT_COUNT, pane_codes=None, minutes=None):
    """Build the deterministic ``(pane_code, minutes)`` backfill plan."""
    panes = list(panes)
    if pane_codes:
        wanted = list(dict.fromkeys(pane_codes))
        by_code = {pane["code"]: pane for pane in panes}
        missing = [code for code in wanted if code not in by_code]
        if missing:
            raise DomainError(404, f"Unknown pane(s) in backfill plan: {', '.join(missing)}")
        panes = [by_code[code] for code in wanted]
    panes = sorted(panes, key=lambda pane: (pane["building_code"], pane["facade"], pane["code"]))
    if not panes:
        raise DomainError(409, "No measured panes available for the backfill plan")

    if minutes is not None:
        grid = [int(value) for value in minutes]
        if not grid or any(not (MIN_EFFORT_MINUTES <= m <= MAX_EFFORT_MINUTES) for m in grid):
            raise DomainError(422, f"Durations must be within {MIN_EFFORT_MINUTES}..{MAX_EFFORT_MINUTES} minutes")
        return [(pane["code"], minutes_value) for pane in panes for minutes_value in grid]

    if count < 1:
        raise DomainError(422, "Backfill count must be at least 1")
    base, remainder = divmod(count, len(panes))
    plan = []
    for index, pane in enumerate(panes):
        item_count = base + (1 if index < remainder else 0)
        plan.extend((pane["code"], minutes) for minutes in duration_grid(item_count))
    return plan[:count]


def item_key(batch, pane_code, minutes):
    return f"{batch}:{pane_code}:{minutes}"


def ensure_ledger(conn, batch, plan):
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO screening_backfill_items (item_key, batch_code, pane_code, exposure_minutes) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (batch_code, pane_code, exposure_minutes) DO NOTHING",
            [
                (item_key(batch, code, minutes), batch, code, minutes)
                for code, minutes in plan
            ],
        )


def _pending_keys(conn, batch):
    return [
        row["item_key"]
        for row in conn.execute(
            "SELECT item_key FROM screening_backfill_items "
            "WHERE batch_code=%s AND status IN ('pending','failed') ORDER BY item_key",
            (batch,),
        ).fetchall()
    ]


def ledger_counts(conn, batch):
    rows = conn.execute(
        "SELECT status, count(*) AS total FROM screening_backfill_items WHERE batch_code=%s "
        "GROUP BY status",
        (batch,),
    ).fetchall()
    counts = {"done": 0, "pending": 0, "failed": 0}
    for row in rows:
        counts[row["status"]] = row["total"]
    counts["total"] = sum(counts.values())
    return counts


def _record_failure(conn, key, exc):
    with conn.transaction():
        conn.execute(
            "UPDATE screening_backfill_items SET status='failed', attempts=attempts+1, "
            "last_error=%s, updated_at=now() WHERE item_key=%s",
            (str(exc)[:500], key),
        )


def run_backfill(
    *,
    batch=DEFAULT_BATCH,
    count=DEFAULT_COUNT,
    pane_codes=None,
    minutes=None,
    limit=None,
    stop_event=None,
    on_progress=None,
):
    """Run (or resume) the backfill batch and return a statistics dict."""
    started = time.perf_counter()
    stop_event = stop_event or threading.Event()
    conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=5)
    try:
        with conn.transaction():
            panes = conn.execute(
                "SELECT code, building_code, facade FROM facade_panes "
                "ORDER BY building_code, facade, code",
            ).fetchall()
            plan = build_plan(panes, count=count, pane_codes=pane_codes, minutes=minutes)
            ensure_ledger(conn, batch, plan)
            evidence, _digest = cohort(conn)
            model = fit_rate_model(evidence)
            keys = _pending_keys(conn, batch)
            initial = ledger_counts(conn, batch)

        stats = {
            "batch": batch,
            "plan_items": len(plan),
            "ledger_total": initial["total"],
            "already_done": initial["done"],
            "processed": 0,
            "done": 0,
            "skipped": 0,
            "failed": 0,
            "stopped": False,
            "screening_ids": [],
        }

        for key in keys:
            if stop_event.is_set():
                stats["stopped"] = True
                break
            if limit is not None and stats["processed"] >= limit:
                break
            stats["processed"] += 1
            status, screening_id = "failed", None
            try:
                with conn.transaction():
                    item = conn.execute(
                        "SELECT item_key, pane_code, exposure_minutes, status "
                        "FROM screening_backfill_items WHERE item_key=%s FOR UPDATE",
                        (key,),
                    ).fetchone()
                    if item is None or item["status"] == "done":
                        status = "skipped"
                        screening_id = item["screening_id"] if item else None
                    else:
                        result = calculate(
                            conn,
                            item["pane_code"],
                            item["exposure_minutes"],
                            model=model,
                            idempotency_key=key,
                        )
                        conn.execute(
                            "UPDATE screening_backfill_items SET status='done', screening_id=%s, "
                            "attempts=attempts+1, last_error=NULL, finished_at=now(), updated_at=now() "
                            "WHERE item_key=%s",
                            (result["id"], key),
                        )
                        status = "done"
                        screening_id = result["id"]
            except Exception as exc:  # noqa: BLE001 - record and continue the batch
                stats["failed"] += 1
                try:
                    _record_failure(conn, key, exc)
                except Exception:  # noqa: BLE001 - never mask the original failure
                    pass
                if on_progress is not None:
                    on_progress(stats, key, "failed")
                continue

            if status == "done":
                stats["done"] += 1
                if screening_id is not None:
                    stats["screening_ids"].append(screening_id)
            elif status == "skipped":
                stats["skipped"] += 1
            if on_progress is not None:
                on_progress(stats, key, status)

        with conn.transaction():
            final = ledger_counts(conn, batch)
    finally:
        conn.close()

    elapsed = time.perf_counter() - started
    return {
        **stats,
        "elapsed_seconds": round(elapsed, 3),
        "throughput_per_second": round(stats["done"] / elapsed, 2) if elapsed > 0 and stats["done"] else 0.0,
        "ledger_done": final["done"],
        "ledger_pending": final["pending"],
        "ledger_failed": final["failed"],
        "completed": final["done"] == final["total"],
    }
