"""Offline, expanding-window shadow models. No live artifact reads or writes."""

from dataclasses import dataclass

import numpy as np

from core.meta_labeling import (
    _compute_roc_auc,
    _fit_ridge_logistic_irls,
    _sigmoid,
    _standardize_fit,
)


@dataclass(frozen=True)
class Sample:
    day: str
    ready: str | None
    symbol: str
    features: tuple
    label: int | None
    kind: str
    net: float
    timestamp: float = 0.0


def folds(samples, days, horizon):
    # Ends of labels (not starts) must precede a full embargo in exchange sessions.
    idx = {d: i for i, d in enumerate(days)}
    for start in range(60, len(days), 40):
        train = [r for r in samples if r.ready and idx[r.ready] < start - horizon]
        test = [r for r in samples if start <= idx[r.day] < start + 40]
        if len(train) >= 40 and test:
            yield train, test


def arrays(rows):
    return np.array([s.features for s in rows], float), np.array(
        [s.label for s in rows], float
    )


def estimator(name, x, y):
    if name == "ridge":
        z, m, s = _standardize_fit(x)
        weights, bias = _fit_ridge_logistic_irls(z, y)
        return lambda data: _sigmoid(((data - m) / s) @ weights + bias)
    import lightgbm as lgb

    model = lgb.train(
        dict(
            objective="binary",
            verbosity=-1,
            num_threads=1,
            num_leaves=5,
            min_data_in_leaf=10,
            learning_rate=0.05,
            seed=42,
            deterministic=True,
            force_col_wise=True,
        ),
        lgb.Dataset(x, label=y),
        num_boost_round=50,
    )
    return lambda data: model.predict(data, num_threads=1)


def evaluate(samples, days, horizon, name="ridge"):
    result = {
        "model": name,
        "samples": sum(s.label is not None for s in samples),
        "mode": "shadow",
        "status": "COLLECTING",
        "folds": [],
    }
    predictions = []
    forecasts = []
    for train, test in folds(samples, days, horizon):
        boundary = sorted(set(s.day for s in train))
        cut = boundary[int(0.75 * len(boundary))]
        fit = [s for s in train if s.ready < cut]
        calibration = [s for s in train if s.day >= cut]
        if (
            len(fit) < 30
            or len(calibration) < 10
            or min(len({s.label for s in subset}) for subset in (fit, calibration)) < 2
        ):
            continue
        x, y = arrays(fit)
        if min(y.sum(), len(y) - y.sum()) < 10:
            continue
        try:
            predict = estimator(name, x, y)
        except (ImportError, OSError):
            result["status"] = "DEPENDENCY_MISSING"
            return result, []

        def logits(data):
            p = np.clip(predict(data), 1e-6, 1 - 1e-6)
            return np.log(p / (1 - p)).reshape(-1, 1)

        cx, cy = arrays(calibration)
        weight, bias = _fit_ridge_logistic_irls(logits(cx), cy)
        tx, ty = arrays(test)
        prob = _sigmoid(logits(tx) @ weight + bias)
        baseline = float(y.mean())
        forecasts.extend((r, float(p), baseline) for r, p in zip(test, prob))
        mature = np.array([r.label is not None for r in test])
        if not mature.any():
            continue
        test = [r for r in test if r.label is not None]
        ty = ty[mature]
        prob = prob[mature]
        result["folds"].append(
            {
                "train_end": max(r.ready for r in train),
                "test_start": min(r.day for r in test),
                "test_end": max(r.day for r in test),
                "n": len(test),
                "brier": float(np.mean((ty - prob) ** 2)),
            }
        )
        predictions.extend((r, float(p), baseline) for r, p in zip(test, prob))
    if predictions:
        y = np.array([r.label for r, p, b in predictions])
        p = np.array([p for r, p, b in predictions])
        ref = np.array([b for r, p, b in predictions])
        brier = float(np.mean((p - y) ** 2))
        skill = 1 - brier / np.mean((ref - y) ** 2)
        auc = _compute_roc_auc(y, p) if len(set(y)) == 2 else None
        curve = []
        for lo in np.arange(0, 1, 0.2):
            mask = (p >= lo) & (p < lo + 0.2)
            if mask.any():
                curve.append(
                    dict(
                        count=int(mask.sum()),
                        predicted=p[mask].mean(),
                        actual=y[mask].mean(),
                    )
                )
        result.update(
            auc=auc,
            brier=brier,
            brier_skill=skill,
            calibration=curve,
            oos_n=len(y),
            mean_net_accepted=np.mean([r.net for r, pr, _ in predictions if pr >= 0.5])
            if (p >= 0.5).any()
            else None,
        )
        if len(result["folds"]) >= 3 and len({r.day for r, _, _ in predictions}) >= 120:
            result["status"] = (
                "REVIEW" if auc and auc > 0.52 and skill > 0 else "REJECTED"
            )
    return result, forecasts
