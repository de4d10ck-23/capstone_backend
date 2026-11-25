"""Offline, reproducible RF experiment; never overwrites production artifacts.

Run: python ml/improve_model.py
Labels/weather in the snapshot are scenario-generated, not prospective outcomes.
The previously inspected test set is a historical comparison, not fresh evidence.
"""
import hashlib
import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, confusion_matrix, fbeta_score, precision_score, recall_score
from sklearn.model_selection import GroupShuffleSplit, StratifiedGroupKFold, train_test_split

ROOT = Path(__file__).resolve().parent
FEATURES = ["flood_susceptibility_level", "landslide_susceptibility_level",
            "rainfall_intensity_mm", "cumulative_48h_rainfall_mm",
            "temperature_celsius", "humidity_percent", "source_type_code"]
BASE = dict(n_estimators=100, max_depth=6, min_samples_split=4,
            min_samples_leaf=2, class_weight="balanced", random_state=42)


def metrics(y, pred):
    tn, fp, fn, tp = confusion_matrix(y, pred, labels=[0, 1]).ravel()
    return dict(accuracy=float(accuracy_score(y, pred)),
                precision=float(precision_score(y, pred, zero_division=0)),
                recall=float(recall_score(y, pred, zero_division=0)),
                f2=float(fbeta_score(y, pred, beta=2, zero_division=0)),
                specificity=float(tn / (tn + fp)) if tn + fp else 0.0,
                safe_precision=float(tn / (tn + fn)) if tn + fn else 0.0,
                tn=int(tn), fp=int(fp), fn=int(fn), tp=int(tp))


def candidates():
    yield dict(BASE)
    for depth, leaf in [(6, 2), (10, 2), (None, 1), (None, 4)]:
        for weight in [None, {0: 1, 1: 2}]:
            yield dict(BASE, max_depth=depth, min_samples_leaf=leaf, class_weight=weight)


def experiment(name, X, y, groups, train, test, output):
    Xtr, ytr, gtr = X[train], y[train], groups[train]
    folds = list(StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=42)
                 .split(Xtr, ytr, gtr))
    for fit, val in folds:
        assert not set(gtr[fit]) & set(gtr[val])
        assert len(np.unique(ytr[fit])) == 2
    trials = []
    for i, params in enumerate(candidates()):
        oof = np.full(len(train), np.nan)
        for fit, val in folds:
            model = RandomForestClassifier(**params, n_jobs=-1).fit(Xtr[fit], ytr[fit])
            oof[val] = model.predict_proba(Xtr[val])[:, 1]
        assert np.isfinite(oof).all()
        for threshold in np.linspace(.20, .80, 25):
            score = metrics(ytr, oof >= threshold)
            trials.append(dict(parameters=params, threshold=float(threshold), validation=score))
        print(f"{name}: completed candidate {i + 1}/9", flush=True)

    # Predeclared experimental constraints, not certified safety requirements.
    eligible = [t for t in trials if t['validation']['precision'] >= .85
                and t['validation']['specificity'] >= .50]
    if not eligible:
        raise RuntimeError('No candidate meets validation constraints; do not relax using test results.')
    selected = max(eligible, key=lambda t: (t['validation']['f2'],
                                           t['validation']['accuracy'],
                                           t['validation']['precision']))
    # Test labels are consulted only after parameters and threshold are selected.
    baseline = RandomForestClassifier(**BASE).fit(Xtr, ytr)
    candidate = RandomForestClassifier(**selected['parameters']).fit(Xtr, ytr)
    predictions = candidate.predict_proba(X[test])[:, 1] >= selected['threshold']
    artifact = output / f'{name}_candidate.joblib'
    joblib.dump(dict(pipeline=candidate, feature_columns=FEATURES,
                     decision_threshold=selected['threshold'],
                     experimental_only=True, data_provenance='scenario-generated'), artifact)
    restored = joblib.load(artifact)
    assert np.array_equal(predictions, restored['pipeline'].predict_proba(X[test])[:, 1]
                          >= restored['decision_threshold'])
    pd.DataFrame(dict(row_index=test, actual=y[test],
                      baseline=baseline.predict(X[test]), candidate=predictions.astype(int))) \
        .to_csv(output / f'{name}_predictions.csv', index=False)
    result = dict(train_rows=len(train), test_rows=len(test),
                  overlapping_stations=len(set(groups[train]) & set(groups[test])),
                  train_indices=train.tolist(), test_indices=test.tolist(),
                  selected=selected, baseline=metrics(y[test], baseline.predict(X[test])),
                  candidate=metrics(y[test], predictions), trials=trials)
    print(json.dumps({k: result[k] for k in ['baseline', 'candidate']}, indent=2), flush=True)
    return result


def main():
    path = ROOT / 'water_quality_dataset.csv'
    df = pd.read_csv(path)
    X = df[FEATURES].to_numpy()
    y = df.target_unsafe.to_numpy()
    groups = df[['barangay', 'station_name']].fillna('').astype(str).agg('|'.join, axis=1).to_numpy()
    assert np.isfinite(X).all() and set(y) == {0, 1}
    output = ROOT / 'improvement_experiment'
    output.mkdir(exist_ok=True)
    rows = np.arange(len(df))
    legacy = train_test_split(rows, test_size=.2, random_state=42, stratify=y)
    grouped = next(GroupShuffleSplit(n_splits=1, test_size=.2, random_state=42).split(X, y, groups))
    assert not set(groups[grouped[0]]) & set(groups[grouped[1]])
    report = dict(dataset_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                  caveats=['Scenario-generated weather and labels; not real-world forecast validation.',
                           'Historical test results were previously inspected; comparison is exploratory.',
                           'Station holdout reuses the existing dataset; it is not a new prospective test.',
                           'Validation scores select the candidate and are not unbiased final estimates.',
                           'Production combines RF probabilities with hazard adjustments and different thresholds; this experiment does not validate that combined system.'],
                  selection='Maximum grouped out-of-fold F2 subject to precision >= 0.85 and specificity >= 0.50; ties by accuracy then precision.',
                  protocols={})
    for name, (train, test) in [('historical_split', legacy), ('station_holdout', grouped)]:
        assert not set(train) & set(test)
        report['protocols'][name] = experiment(name, X, y, groups, train, test, output)
    (output / 'report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    lines = ['Exploratory Random Forest improvement experiment', report['selection'], *report['caveats'], '']
    for name, result in report['protocols'].items():
        lines.append(name + ':')
        for model in ['baseline', 'candidate']:
            m = result[model]
            lines.append(f"  {model}: accuracy={m['accuracy']:.2%}, precision={m['precision']:.2%}, recall={m['recall']:.2%}, TN={m['tn']}, FP={m['fp']}, FN={m['fn']}, TP={m['tp']}")
        lines.append(f"  Selected threshold: {result['selected']['threshold']:.3f}")
    (output / 'summary.txt').write_text('\n'.join(lines), encoding='utf-8')
    print('\n'.join(lines))


if __name__ == '__main__':
    main()
