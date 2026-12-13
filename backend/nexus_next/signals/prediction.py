"""Small explainable model. All returns are unleveraged fractions, fees excluded."""

from collections import defaultdict
from math import isfinite
from statistics import mean

FEATURES = ("momentum", "sector_63", "vs_index", "vs_sector", "sector", "relative_volume",
            "above_vwap", "breadth", "index_move", "volatility_ratio", "pullback", "range")
RIDGE_PENALTY = 10.0


def features(candidate, row, relative, market, setup):
    values = [
        candidate.score, relative["sector_63"], relative["vs_index"], relative["vs_sector"],
        relative["sector"], min(10.0, row["relative"]), row["close"] / row["vwap"] - 1,
        market["breadth"], market["move"], market["volatility_ratio"],
        float(setup == "pullback"), row["typical_range"],
    ]
    if not all(map(isfinite, values)):
        raise ValueError("Invalid predictor values")
    return values


def bucket(values):
    return f"{int(values[10])}/{int(values[0] >= 0.5)}/{int(values[5] >= 2)}"


def fit(observations, cutoff, *, minimum=100):
    """Only completed round trips whose exit was known by the training cutoff."""
    import numpy as np

    samples = [r for r in observations if r["entry_day"] <= r["exit_day"] < cutoff]
    if len(samples) < minimum:
        return None
    x = np.array([r["features"] for r in samples], dtype=float)
    y = np.array([r["gross"] for r in samples], dtype=float)
    if x.shape != (len(samples), len(FEATURES)) or not np.isfinite(x).all() or not np.isfinite(y).all():
        raise ValueError("Unexpected model training data")
    center = x.mean(axis=0)
    scale = np.maximum(x.std(axis=0), 1e-8)
    z = (x - center) / scale
    slope = np.linalg.solve(z.T @ z + RIDGE_PENALTY * np.eye(len(FEATURES)), z.T @ (y - y.mean()))
    reliability = defaultdict(list)
    for r in samples:
        reliability[bucket(r["features"])].append(r["net"])
    return {
        "cutoff": cutoff, "latest_label": max(r["exit_day"] for r in samples),
        "samples": len(samples), "names": list(FEATURES), "penalty": RIDGE_PENALTY,
        "center": center.tolist(), "scale": scale.tolist(), "slope": slope.tolist(), "mean": float(y.mean()),
        "reliability": {group: {"count": len(v), "positive": sum(int(x > 0) for x in v),
                                "mean_net": mean(v)} for group, v in reliability.items()},
    }


def predict(values, risk_fraction, day, model=None, *, ridge=False):
    similar = None
    if model:
        if (model["latest_label"] >= day or model["cutoff"] > day or model["names"] != list(FEATURES)
                or model["latest_label"] >= model["cutoff"]):
            raise ValueError("Model was unavailable at the signal cutoff")
        similar = model["reliability"].get(bucket(values))
    if ridge:
        if not model:
            raise ValueError("Ridge prediction requires a frozen prior fit")
        predicted = model["mean"] + sum(
            weight * (x - center) / scale for x, center, scale, weight in
            zip(values, model["center"], model["scale"], model["slope"], strict=True)
        )
        if not isfinite(predicted):
            raise ValueError("Invalid ridge output")
        return min(predicted, 2 * risk_fraction), similar
    # A testable price objective, never presented as a learned forecast or win rate.
    momentum, medium, index, sector, _, volume, _, _, _, _, _, width = values
    strength = 0.5 * momentum + 0.5 * min(1.0, max(0.0, 0.5 + 2 * medium))
    projected = (width * (0.25 + 0.25 * strength) + 0.20 * (index + sector))
    return min(2 * risk_fraction, projected * min(1.2, 0.8 + volume / 10)), similar
