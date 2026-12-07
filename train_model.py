import json
import os

import joblib
import numpy as np
import pandas as pd
import xgboost as xgb
from sklearn.metrics import mean_absolute_error, mean_poisson_deviance
from sklearn.model_selection import GroupKFold

from features import TARGET_COLUMNS, engineer_features

TRAINING_CSV = "training_data.csv"
MODEL_ARTIFACT_PATH = "models/xgb_vulnerability_models.joblib"
METRICS_PATH = "models/cv_metrics.json"
N_SPLITS = 5

# Kleine Auswahl an Konfigurationen; pro Target gewinnt die mit der niedrigsten CV-Deviance.
CONFIGS = {
    "poisson_base": dict(
        objective="count:poisson", n_estimators=400, learning_rate=0.03,
        max_depth=3, min_child_weight=10, subsample=0.8, colsample_bytree=0.5,
        reg_lambda=10, reg_alpha=1,
    ),
    "poisson_strong_reg": dict(
        objective="count:poisson", n_estimators=500, learning_rate=0.03,
        max_depth=3, min_child_weight=20, subsample=0.7, colsample_bytree=0.3,
        reg_lambda=20, reg_alpha=2,
    ),
    "poisson_shallow": dict(
        objective="count:poisson", n_estimators=400, learning_rate=0.05,
        max_depth=2, min_child_weight=5, subsample=0.8, colsample_bytree=0.5,
        reg_lambda=10, reg_alpha=1,
    ),
    "tweedie": dict(
        objective="reg:tweedie", tweedie_variance_power=1.3, n_estimators=400,
        learning_rate=0.03, max_depth=3, min_child_weight=10, subsample=0.8,
        colsample_bytree=0.5, reg_lambda=10, reg_alpha=1,
    ),
}


def build_model(base_score: float, params: dict) -> xgb.XGBRegressor:
    return xgb.XGBRegressor(
        **params,
        base_score=base_score,
        random_state=42,
        n_jobs=-1,
    )


def weighted_scores(y, pred, w):
    pred = np.clip(np.asarray(pred, dtype=float), 1e-9, None)
    mae = mean_absolute_error(y, pred, sample_weight=w)
    dev = mean_poisson_deviance(y, pred, sample_weight=w)
    return float(mae), float(dev)


def cv_predict(X, y, groups, w, params):
    """Out-of-fold Vorhersagen (gruppiert nach Paket) plus Trainingsmittelwert als Baseline."""
    n_splits = min(N_SPLITS, groups.nunique())
    oof = np.zeros(len(y))
    base = np.zeros(len(y))
    for tr, te in GroupKFold(n_splits=n_splits).split(X, y, groups):
        model = build_model(max(float(y.iloc[tr].mean()), 1e-5), params)
        model.fit(X.iloc[tr], y.iloc[tr], sample_weight=w.iloc[tr])
        oof[te] = model.predict(X.iloc[te])
        base[te] = y.iloc[tr].mean()
    return oof, base


def train_and_save_models():
    df = pd.read_csv(TRAINING_CSV)
    X = engineer_features(df)
    feature_columns = list(X.columns)

    # "pkg:npm/react@19.1.1" -> "pkg:npm/react"
    groups = df["purl"].astype(str).str.rsplit("@", n=1).str[0]

    # Jedes Paket zählt gleich viel, egal wie viele Versionen es hat (Mittelwert der Gewichte = 1).
    w = 1.0 / groups.map(groups.value_counts())
    w = w / w.mean()

    print(f"Zeilen: {len(df)} | Pakete: {groups.nunique()} | Features: {len(feature_columns)}\n")

    models = {}
    metrics = {}

    for target in TARGET_COLUMNS:
        y = df[target].fillna(0).astype(float)
        zero_share = float((y == 0).mean())

        if y.sum() == 0:
            # Konstantes Ziel: kein CV nötig, Modell wird nur für das gleiche Artefakt-Format trainiert.
            final = build_model(1e-5, CONFIGS["poisson_base"])
            final.fit(X, y, sample_weight=w)
            models[target] = final
            metrics[target] = {"constant_zero": True}
            print(f"[{target}] immer 0 -> kein CV, trivial 0 vorhergesagt")
            continue

        best_name, best_dev, best_mae, best_base = None, np.inf, None, None
        for name, params in CONFIGS.items():
            oof, base = cv_predict(X, y, groups, w, params)
            mae, dev = weighted_scores(y, oof, w)
            print(f"[{target}] {name:<20} CV MAE {mae:.4f} | Dev {dev:.4f}")
            if dev < best_dev:
                best_name, best_dev, best_mae = name, dev, mae
                best_base = weighted_scores(y, base, w)

        bmae, bdev = best_base
        verdict = "besser als Baseline" if best_dev < bdev else "NICHT besser als Baseline"
        print(
            f"[{target}] -> beste Config: {best_name} | CV MAE {best_mae:.4f} | Dev {best_dev:.4f} "
            f"| Baseline MAE {bmae:.4f} | Dev {bdev:.4f} | Nullanteil {zero_share:.0%} | {verdict}\n"
        )

        # Finales Modell auf 100 % der Pakete mit der besten Config
        final = build_model(max(float(y.mean()), 1e-5), CONFIGS[best_name])
        final.fit(X, y, sample_weight=w)
        models[target] = final

        metrics[target] = {
            "config": best_name,
            "cv_mae": best_mae,
            "cv_poisson_deviance": best_dev,
            "baseline_mae": bmae,
            "baseline_poisson_deviance": bdev,
            "zero_share": zero_share,
        }

    os.makedirs(os.path.dirname(MODEL_ARTIFACT_PATH), exist_ok=True)
    joblib.dump({"models": models, "feature_columns": feature_columns}, MODEL_ARTIFACT_PATH)
    with open(METRICS_PATH, "w", encoding="utf-8") as f:
        json.dump(metrics, f, indent=2)

    print(f"Modelle gespeichert: {MODEL_ARTIFACT_PATH}")
    print(f"Metriken gespeichert: {METRICS_PATH}")


if __name__ == "__main__":
    train_and_save_models()