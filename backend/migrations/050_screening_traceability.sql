-- Duration-invariant screening risk, sample-level provenance and the
-- resumable nightly backfill ledger.

-- The canonical normalized risk is stored next to the predicted count so
-- every duration probe of the same pane/cohort reports one identical rate.
ALTER TABLE pane_screenings
    ADD COLUMN IF NOT EXISTS rate_per_100_minutes double precision,
    ADD COLUMN IF NOT EXISTS model_version text NOT NULL DEFAULT 'rate-offset-poisson-v1',
    ADD COLUMN IF NOT EXISTS idempotency_key text;

-- Rows written by the previous duration-coupled model still get a rate.
UPDATE pane_screenings
SET rate_per_100_minutes = predicted_incidents * 100.0 / exposure_minutes
WHERE rate_per_100_minutes IS NULL;

ALTER TABLE pane_screenings
    ALTER COLUMN rate_per_100_minutes SET NOT NULL;

-- Deterministic retry key for batch-created screenings; API screenings leave
-- this NULL and keep their normal auto-generated identity.
CREATE UNIQUE INDEX IF NOT EXISTS pane_screenings_idempotency_key_uidx
    ON pane_screenings (idempotency_key)
    WHERE idempotency_key IS NOT NULL;

-- Every reference survey used to fit the screening model is linked here,
-- ordered by its record number, together with the cohort SHA-256 digest.
CREATE TABLE IF NOT EXISTS screening_reference_samples (
    screening_id bigint NOT NULL REFERENCES pane_screenings (id) ON DELETE CASCADE,
    reference_code text NOT NULL REFERENCES reference_surveys (code),
    position integer NOT NULL CHECK (position >= 0),
    cohort_digest text NOT NULL CHECK (length(cohort_digest) = 64),
    PRIMARY KEY (screening_id, reference_code)
);

CREATE INDEX IF NOT EXISTS screening_reference_samples_reference_idx
    ON screening_reference_samples (reference_code);

-- One deterministic ledger item per planned backfill screening. Items are
-- claimed and completed in short transactions; reruns resume pending/failed
-- items and never create a second screening for the same item key.
CREATE TABLE IF NOT EXISTS screening_backfill_items (
    item_key text PRIMARY KEY,
    batch_code text NOT NULL CHECK (length(batch_code) BETWEEN 1 AND 64),
    pane_code text NOT NULL REFERENCES facade_panes (code),
    exposure_minutes integer NOT NULL CHECK (exposure_minutes BETWEEN 60 AND 3600),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'failed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    screening_id bigint REFERENCES pane_screenings (id),
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    UNIQUE (batch_code, pane_code, exposure_minutes)
);

CREATE INDEX IF NOT EXISTS screening_backfill_items_status_idx
    ON screening_backfill_items (batch_code, status);
