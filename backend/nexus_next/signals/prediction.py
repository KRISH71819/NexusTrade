"""Small explainable model. All returns are unleveraged fractions, fees excluded."""

from collections import defaultdict
from math import exp, isfinite
from statistics import mean

FEATURES = ("momentum", "sector_63", "vs_index", "vs_sector", "sector", "relative_volume",
            "above_vwap", "breadth", "index_move", "volatility_ratio", "pullback", "range",
            "remaining_fraction", "spread", "last_bar_return")
RIDGE_PENALTY = 10.0


def features(candidate, row, relative, market, setup, *, fraction=1.0, quote=None):
    values = [
        candidate.score, relative["sector_63"], relative["vs_index"], relative["vs_sector"],
        relative["sector"], min(10.0, row["relative"]), row["close"] / row["vwap"] - 1,
        market["breadth"], market["move"], market["volatility_ratio"],
        float(setup == "pullback"), row["typical_range"], fraction,
        (quote.ask - quote.bid) / quote.bid if quote and quote.bid > 0 else 0.0,
        row["close"] / (row.get("prior_close") or row["close"]) - 1,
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
    if (x.shape != (len(samples), len(FEATURES)) or not np.isfinite(x).all()
            or not np.isfinite(y).all() or not all(isfinite(r["net"]) for r in samples)):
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


def linear(values, model):
    result = model["mean"] + sum(
        weight * (x - center) / scale for x, center, scale, weight in
        zip(values, model["center"], model["scale"], model["slope"], strict=True)
    )
    if not isfinite(result):
        raise ValueError("Invalid ridge output")
    return result


def sigmoid(x):
    return 1 / (1 + exp(-max(-35.0, min(35.0, x))))


def calibrated_fit(observations, cutoff, *, pilot=False):
    """Fit midpoint returns, then calibrate on later, disjoint completed sessions.

    The pilot is for diagnostics only. Calibration scores on this split never
    count as independent tests. Overlapping multi-session labels are purged.
    """
    import numpy as np

    known = [r for r in observations if r["entry_day"] <= r["exit_day"] < cutoff]
    dates = sorted({r["entry_day"] for r in known})
    if len(dates) < (2 if pilot else 20):
        return None
    split = dates[-max(1 if pilot else 5, len(dates) // 5)]
    model = fit(known, split, minimum=20 if pilot else 100)
    cal = [r for r in known if r["entry_day"] >= split]
    if not model or len(cal) < (10 if pilot else 40):
        return None
    raw = np.array([linear(r["features"], model) for r in cal])
    actual = np.array([r["gross"] for r in cal])
    if not np.isfinite(actual).all() or not all(isfinite(r["net"]) for r in cal):
        raise ValueError("Non-finite calibration labels")
    # Shrink a noisy calibration slope towards zero, never invert the signal.
    center = float(raw.mean())
    dx = raw - center
    slope = float(np.clip(dx @ (actual - actual.mean()) / (dx @ dx + 0.0001), 0, 1))
    scale = max(float(raw.std()), 0.001)
    x = np.column_stack((np.ones(len(cal)), dx / scale))
    y = np.array([float(r["net"] > 0) for r in cal])
    # Penalised logistic calibration for the chance of a positive round trip.
    weights = np.zeros(2)
    penalty = np.diag([1.0, 5.0])
    for _ in range(25):
        p = 1 / (1 + np.exp(-np.clip(x @ weights, -35, 35)))
        hessian = (x.T * (p * (1 - p))) @ x + penalty
        step = np.linalg.solve(hessian, x.T @ (p - y) + penalty @ weights)
        weights -= step
        if float(step @ step) < 1e-12:
            break
    model.update(training_cutoff=split, cutoff=cutoff, pilot=pilot,
                 latest_label=max(r["exit_day"] for r in known),
                 calibration={"samples": len(cal), "days": len(dates), "start": split,
                              "center": center, "scale": scale, "slope": slope,
                              "intercept": float(actual.mean()), "logit": weights.tolist(),
                              "base_rate": float(y.mean())})
    return model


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
        predicted = linear(values, model)
        if calibration := model.get("calibration"):
            delta = predicted - calibration["center"]
            a, b = calibration["logit"]
            similar = {**(similar or {}), "probability": sigmoid(a + b * delta / calibration["scale"]),
                       "calibration_samples": calibration["samples"]}
            predicted = calibration["intercept"] + calibration["slope"] * delta
        return min(predicted, 2 * risk_fraction), similar
    # A testable price objective, never presented as a learned forecast or win rate.
    momentum, medium, index, sector, _, volume, _, _, _, _, _, width = values[:12]
    strength = 0.5 * momentum + 0.5 * min(1.0, max(0.0, 0.5 + 2 * medium))
    projected = (width * (0.25 + 0.25 * strength) + 0.20 * (index + sector))
    return min(2 * risk_fraction, projected * min(1.2, 0.8 + volume / 10)), similar
