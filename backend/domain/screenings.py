"""Persist effort-normalized screening estimates for a measured untreated pane.

The risk stored for a pane is its duration-free per-100-minute rate. The
requested minutes only scale the predicted count, so the risk value and the
priority flag are identical for every legal duration of the same pane and
reference cohort. Each screening records the exact reference samples that
were used.
"""
from pydantic import BaseModel, Field
from psycopg import sql

from core.errors import DomainError
from core.jobs import enqueue
from domain.catalog import pane
from domain.references import cohort
from domain.risk_model import (
    MODEL_VERSION,
    RATE_UNIT_MINUTES,
    fit_rate_model,
    rate_per_100_minutes,
    count_for_minutes,
)

PRIORITY_THRESHOLD = 0.50

# Reuse one fitted booster per cohort digest inside a long-lived worker.
_RATE_MODEL_CACHE: dict[str, object] = {}


class ScreenInput(BaseModel):
    exposure_minutes: int = Field(ge=60, le=3600)
    idempotency_key: str | None = Field(default=None, max_length=128, pattern=r"^[A-Za-z0-9:_-]{1,128}$")


def queue_screening(conn, code, body):
    pane(conn, code)
    return enqueue(conn, "screen_facade", {
        "code": code,
        "minutes": body.exposure_minutes,
        "idempotency_key": body.idempotency_key,
    })


def screening(conn, code, screen_id):
    row = conn.execute(
        "SELECT * FROM pane_screenings WHERE pane_code=%s AND id=%s", (code, screen_id),
    ).fetchone()
    if row is None:
        raise DomainError(404, "Screening estimate not found for this pane")
    return view(conn, row)


def reference_codes(conn, screen_id):
    return [
        row["reference_code"]
        for row in conn.execute(
            "SELECT reference_code FROM screening_reference_samples "
            "WHERE screening_id=%s ORDER BY position, reference_code",
            (screen_id,),
        ).fetchall()
    ]


def reference_samples(conn, screen_id):
    return conn.execute(
        "SELECT r.code, r.glazing, r.reflectance, r.greenery_distance_m, "
        "r.exposure_minutes, r.incidents, s.position, s.cohort_digest "
        "FROM screening_reference_samples s "
        "JOIN reference_surveys r ON r.code = s.reference_code "
        "WHERE s.screening_id=%s ORDER BY s.position, r.code",
        (screen_id,),
    ).fetchall()


def view(conn, row):
    rate = row["rate_per_100_minutes"]
    if rate is None:  # screening rows written before rate storage existed
        rate = row["predicted_incidents"] * RATE_UNIT_MINUTES / row["exposure_minutes"]
    return {
        **row,
        "incidents_per_100_minutes": float(rate),
        "priority": float(rate) >= PRIORITY_THRESHOLD,
        "reference_samples": reference_codes(conn, row["id"]),
    }


def _rate_model(evidence, digest, model):
    if model is not None:
        return model
    cached = _RATE_MODEL_CACHE.get(digest)
    if cached is None:
        cached = fit_rate_model(evidence)
        _RATE_MODEL_CACHE[digest] = cached
    return cached


_INSERT_COLUMNS = (
    "pane_code, exposure_minutes, predicted_incidents, rate_per_100_minutes, "
    "training_digest, training_count, model_version, idempotency_key"
)
_RETURNING = (
    "id, pane_code, exposure_minutes, predicted_incidents, rate_per_100_minutes, "
    "training_digest, training_count, model_version"
)


def _insert_screening(conn, code, minutes, rate, projected, digest, count, idempotency_key):
    params = (code, minutes, projected, rate, digest, count, MODEL_VERSION, idempotency_key)
    if idempotency_key is None:
        return conn.execute(
            f"INSERT INTO pane_screenings ({_INSERT_COLUMNS}) "
            f"VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING {_RETURNING}",
            params,
        ).fetchone()
    # Retry-safe path used by the backfill ledger and idempotent API calls:
    # the deterministic key maps one logical screening to one row.
    return conn.execute(
        f"INSERT INTO pane_screenings ({_INSERT_COLUMNS}) "
        f"VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
        f"ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO UPDATE SET "
        f"  exposure_minutes = EXCLUDED.exposure_minutes, "
        f"  predicted_incidents = EXCLUDED.predicted_incidents, "
        f"  rate_per_100_minutes = EXCLUDED.rate_per_100_minutes, "
        f"  training_digest = EXCLUDED.training_digest, "
        f"  training_count = EXCLUDED.training_count, "
        f"  model_version = EXCLUDED.model_version "
        f"RETURNING {_RETURNING}",
        params,
    ).fetchone()


def _link_samples(conn, screen_id, evidence, digest):
    # One multi-row INSERT for the whole cohort instead of one round trip
    # per reference sample; the cohort is the exact set the model was fit on.
    rows = [
        (screen_id, sample["code"], position, digest)
        for position, sample in enumerate(evidence)
    ]
    row_placeholders = sql.SQL("({})").format(sql.SQL(", ").join(sql.Placeholder() * 4))
    values = sql.SQL(", ").join(row_placeholders for _ in rows)
    statement = sql.SQL(
        "INSERT INTO screening_reference_samples "
        "(screening_id, reference_code, position, cohort_digest) VALUES {} "
        "ON CONFLICT (screening_id, reference_code) DO NOTHING"
    ).format(values)
    conn.execute(statement, [value for row in rows for value in row])


def calculate(conn, code, minutes, *, model=None, idempotency_key=None):
    measured = pane(conn, code)
    evidence, digest = cohort(conn)
    matching_exposures = [
        row["exposure_minutes"] for row in evidence if row["glazing"] == measured["glazing"]
    ]
    if not min(matching_exposures) <= minutes <= max(matching_exposures):
        raise DomainError(409, "Requested effort is outside the training range for this glazing")

    fitted = _rate_model(evidence, digest, model)
    rate = rate_per_100_minutes(fitted, measured)
    projected = count_for_minutes(rate, minutes)

    row = _insert_screening(
        conn, code, minutes, rate, projected, digest, len(evidence), idempotency_key,
    )
    _link_samples(conn, row["id"], evidence, digest)
    return view(conn, row)
