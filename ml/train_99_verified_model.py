"""Train and evaluate the cleaned 99-verified-source (594-scenario) Random Forest model.

Usage (from New/backend):
    python ml/train_99_verified_model.py            # Train, evaluate, and save to ml/verified_99_model/
    python ml/train_99_verified_model.py --install  # Also back up and install as production water_quality_model.pkl
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import (
    accuracy_score,
    classification_report,
    confusion_matrix,
    f1_score,
    fbeta_score,
    precision_score,
    recall_score,
)
from sklearn.model_selection import StratifiedGroupKFold, train_test_split

# Ensure backend root is on sys.path
ML_DIR = Path(__file__).resolve().parent
BACKEND_ROOT = ML_DIR.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from ml.dataset import (
    FEATURE_COLUMNS,
    build_base_records,
    fetch_raw_data,
    generate_scenario_dataset,
)

VERIFIED_STATUSES = {"safe", "contaminated", "undrinkable", "warning"}

BASE_PARAMS = dict(
    n_estimators=100,
    max_depth=6,
    min_samples_split=4,
    min_samples_leaf=2,
    class_weight="balanced",
    random_state=42,
)


def candidate_grid():
    yield dict(BASE_PARAMS)
    for max_depth, min_samples_leaf in [(6, 2), (10, 2), (None, 1), (None, 4)]:
        for class_weight in [None, {0: 1, 1: 2}]:
            yield dict(
                BASE_PARAMS,
                max_depth=max_depth,
                min_samples_leaf=min_samples_leaf,
                class_weight=class_weight,
            )


def load_verified_sources(use_live_db: bool = False):
    if use_live_db:
        raw = fetch_raw_data()
        provenance = "live_supabase_verified_sources"
    else:
        snapshot_path = ML_DIR / "observed_weather" / "current_sources_for_audit.json"
        raw = json.loads(snapshot_path.read_text(encoding="utf-8"))
        provenance = "verified_99_sources_snapshot"

    verified = [
        r for r in raw
        if (r.get("status") or "").strip().lower() in VERIFIED_STATUSES
    ]
    excluded = len(raw) - len(verified)
    print(f"Loaded {len(raw)} water sources -> kept {len(verified)} verified, excluded {excluded} unknown/untested.")
    return verified, provenance


def tune_and_train(X_train, y_train, g_train):
    folds = list(
        StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=42).split(
            X_train, y_train, g_train
        )
    )
    best = None
    for params in candidate_grid():
        oof_probs = np.zeros(len(y_train))
        for fit_idx, val_idx in folds:
            clf = RandomForestClassifier(**params, n_jobs=-1)
            clf.fit(X_train[fit_idx], y_train[fit_idx])
            oof_probs[val_idx] = clf.predict_proba(X_train[val_idx])[:, 1]

        for threshold in np.linspace(0.20, 0.80, 25):
            preds = (oof_probs >= threshold).astype(int)
            tn, fp, fn, tp = confusion_matrix(y_train, preds, labels=[0, 1]).ravel()
            prec = tp / (tp + fp) if (tp + fp) else 0.0
            spec = tn / (tn + fp) if (tn + fp) else 0.0
            if prec >= 0.85 and spec >= 0.50:
                score = (
                    float(fbeta_score(y_train, preds, beta=2, zero_division=0)),
                    float(accuracy_score(y_train, preds)),
                    float(prec),
                )
                if best is None or score > best[0]:
                    best = (score, params, float(threshold))

    if best is None:
        raise RuntimeError("No candidate met the validation constraints (precision >= 0.85, specificity >= 0.50).")

    _, best_params, best_threshold = best
    model = RandomForestClassifier(**best_params, n_jobs=-1)
    model.fit(X_train, y_train)
    return model, best_params, best_threshold


def main():
    parser = argparse.ArgumentParser(description="Train the 99-verified-source Random Forest model.")
    parser.add_argument("--live", action="store_true", help="Fetch stations from live Supabase instead of the saved 99-source snapshot.")
    parser.add_argument("--install", action="store_true", help="Back up and replace production water_quality_model.pkl and metrics.")
    args = parser.parse_args()

    print("=" * 70)
    print("WATERWATCH: 99 VERIFIED SOURCES (594 SCENARIOS) RF TRAINING PIPELINE")
    print("=" * 70)

    verified, provenance = load_verified_sources(use_live_db=args.live)
    base_records = build_base_records(verified)
    df = generate_scenario_dataset(base_records, random_seed=42)

    X = df[FEATURE_COLUMNS].to_numpy()
    y = df["target_unsafe"].to_numpy()
    groups = df[["barangay", "station_name"]].fillna("").astype(str).agg("|".join, axis=1).to_numpy()

    print(f"Dataset size: {len(df)} scenarios | Safe (0): {(y == 0).sum()} | Contaminated (1): {(y == 1).sum()}")

    idx = np.arange(len(df))
    train_idx, test_idx = train_test_split(idx, test_size=0.20, random_state=42, stratify=y)
    X_train, y_train, g_train = X[train_idx], y[train_idx], groups[train_idx]
    X_test, y_test = X[test_idx], y[test_idx]

    print(f"Stratified 80/20 split: {len(train_idx)} train / {len(test_idx)} test")
    print("\nTuning hyperparameters via 5-fold StratifiedGroupKFold...")
    model, best_params, best_threshold = tune_and_train(X_train, y_train, g_train)

    probs = model.predict_proba(X_test)[:, 1]
    preds = (probs >= best_threshold).astype(int)
    cm = confusion_matrix(y_test, preds, labels=[0, 1])
    tn, fp, fn, tp = cm.ravel()

    acc = float(accuracy_score(y_test, preds))
    prec = float(precision_score(y_test, preds, zero_division=0))
    rec = float(recall_score(y_test, preds, zero_division=0))
    f1 = float(f1_score(y_test, preds, zero_division=0))
    spec = float(tn / (tn + fp)) if (tn + fp) else 0.0

    print("\nSelected Hyperparameters:")
    for k, v in best_params.items():
        print(f"  {k}: {v}")
    print(f"  decision_threshold: {best_threshold:.2f}")

    print("\nHeld-Out Test Results (n = {}):".format(len(y_test)))
    print(f"  Accuracy:    {acc * 100:.2f}%")
    print(f"  Precision:   {prec * 100:.2f}%")
    print(f"  Recall:      {rec * 100:.2f}%")
    print(f"  F1-Score:    {f1 * 100:.2f}%")
    print(f"  Specificity: {spec * 100:.2f}%")
    print(f"  Confusion Matrix [[TN, FP], [FN, TP]]: {cm.tolist()}\n")
    print(classification_report(y_test, preds, target_names=["Safe", "Contaminated"], digits=4))

    importances = [
        {
            "feature": name,
            "importance": float(val),
            "percentage": round(float(val) * 100, 2),
        }
        for name, val in sorted(
            zip(FEATURE_COLUMNS, model.feature_importances_),
            key=lambda x: x[1],
            reverse=True,
        )
    ]

    now = datetime.now(timezone.utc)
    out_dir = ML_DIR / "verified_99_model"
    out_dir.mkdir(exist_ok=True)
    df.to_csv(out_dir / "water_quality_dataset_594.csv", index=False)

    test_metrics = {
        "accuracy": acc,
        "precision": prec,
        "recall": rec,
        "f1_score": f1,
        "specificity": spec,
        "tn": int(tn),
        "fp": int(fp),
        "fn": int(fn),
        "tp": int(tp),
        "confusion_matrix": cm.tolist(),
    }

    payload = {
        "pipeline": model,
        "feature_columns": FEATURE_COLUMNS,
        "decision_threshold": best_threshold,
        "model_type": "RandomForestClassifier",
        "model_version": "verified-99-sources-rf-v1",
        "trained_at": now.isoformat(),
        "hyperparameters": model.get_params(),
        "test_metrics": test_metrics,
        "feature_importance": importances,
        "evaluation_scope": provenance,
    }

    model_out = out_dir / "water_quality_model_99.pkl"
    joblib.dump(payload, model_out)

    metrics_doc = {
        "study": "Cleaned 99 Verified Sources Random Forest (594 Scenarios)",
        "timestamp": now.isoformat(),
        "total_samples": int(len(df)),
        "verified_sources": int(len(verified)),
        "feature_count": len(FEATURE_COLUMNS),
        "features": FEATURE_COLUMNS,
        "train_rows": int(len(train_idx)),
        "test_rows": int(len(test_idx)),
        "evaluation_threshold": best_threshold,
        "held_out_test_metrics": {"Random Forest (Proposed Ensemble)": test_metrics},
        "feature_importances": importances,
        "evaluation_scope": provenance,
    }
    metrics_out = out_dir / "model_evaluation_metrics_99.json"
    metrics_out.write_text(json.dumps(metrics_doc, indent=2), encoding="utf-8")

    print(f"Saved model artifact to:   {model_out}")
    print(f"Saved metrics JSON to:     {metrics_out}")
    print(f"Saved 594-row dataset to:  {out_dir / 'water_quality_dataset_594.csv'}")

    if args.install:
        backup_dir = ML_DIR / "model_backups" / now.strftime("%Y%m%dT%H%M%S%fZ")
        backup_dir.mkdir(parents=True, exist_ok=True)
        for fname in ["water_quality_model.pkl", "model_evaluation_metrics.json"]:
            p = ML_DIR / fname
            if p.exists():
                shutil.copy2(p, backup_dir / fname)
        payload["activated_at"] = now.isoformat()
        payload["source_artifact_sha256"] = hashlib.sha256(model_out.read_bytes()).hexdigest()
        joblib.dump(payload, ML_DIR / "water_quality_model.pkl")
        (ML_DIR / "model_evaluation_metrics.json").write_text(
            json.dumps(metrics_doc, indent=2), encoding="utf-8"
        )
        print(f"\nInstalled as production model! Previous model backed up to: {backup_dir}")


if __name__ == "__main__":
    main()
