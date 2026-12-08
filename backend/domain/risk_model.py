"""Estimate a duration-normalized bird-strike risk rate for a pane.

The screening risk is the expected number of incidents per 100 patrol
minutes for the pane's measured attributes (reflectance, greenery
distance, glazing). Patrol duration is *exposure*: reference surveys of
different lengths are modelled with a Poisson offset for their minutes,
and a screening at ``minutes`` reports ``rate * minutes / 100`` as its
predicted count.

Consequences that the screening contract relies on:

* the per-100-minute risk and the priority conclusion for one pane are
  independent of the requested duration;
* the predicted count grows linearly (hence strictly) with duration;
* the fitted rate is a deterministic function of the attested cohort, so
  the cohort SHA-256 digest identifies exactly the reference samples used.
"""
import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor

from domain.catalog import Glazing

RATE_UNIT_MINUTES = 100.0
MODEL_VERSION = "rate-offset-poisson-v1"
MATERIALS = tuple(material.value for material in Glazing)

# Feature order shared by training rows and measured panes:
# reflectance (risk increases), greenery distance (risk decreases), then
# one-hot glazing materials (unordered).
MONOTONIC_CST = [1, -1, 0, 0, 0]


def pane_features(pane):
    """Duration-free feature vector for a measured pane."""
    return [
        float(pane["reflectance"]),
        float(pane["greenery_distance_m"]),
        *[int(pane["glazing"] == material) for material in MATERIALS],
    ]


def training_frame(records):
    """Build ``(features, rate_target, exposure_weight)`` for the cohort.

    The target is incidents per 100 minutes. Weighting each rate by its
    exposure turns the weighted Poisson fit into the Poisson count model
    with a ``log(minutes / 100)`` offset, so long surveys inform the rate
    estimate proportionally more than noisy short ones.
    """
    features = np.array([pane_features(row) for row in records], dtype=float)
    rate = np.array(
        [row["incidents"] * RATE_UNIT_MINUTES / row["exposure_minutes"] for row in records],
        dtype=float,
    )
    exposure_weight = np.array(
        [row["exposure_minutes"] / RATE_UNIT_MINUTES for row in records],
        dtype=float,
    )
    return features, rate, exposure_weight


def fit_rate_model(records):
    """Fit the deterministic Poisson-boosted rate model on the cohort."""
    features, rate, exposure_weight = training_frame(records)
    model = HistGradientBoostingRegressor(
        loss="poisson",
        max_iter=70,
        max_leaf_nodes=8,
        min_samples_leaf=6,
        monotonic_cst=MONOTONIC_CST,
        random_state=31,
    )
    model.fit(features, rate, sample_weight=exposure_weight)
    return model


def rate_per_100_minutes(model, pane) -> float:
    """Stable pane risk in expected incidents per 100 patrol minutes."""
    return float(model.predict([pane_features(pane)])[0])


def count_for_minutes(rate_per_100: float, minutes: int) -> float:
    """Convert the stable rate into the predicted count at ``minutes``."""
    return rate_per_100 * minutes / RATE_UNIT_MINUTES


def estimate(pane, minutes, records, model=None):
    """Expected incident count at ``minutes`` of effort (screening entry).

    Accepts a pre-fitted ``model`` so a batch of screenings over one
    cohort fits the booster only once.
    """
    fitted = model if model is not None else fit_rate_model(records)
    rate = rate_per_100_minutes(fitted, pane)
    return count_for_minutes(rate, minutes)
