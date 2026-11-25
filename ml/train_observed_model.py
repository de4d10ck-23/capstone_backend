"""Exploratory weather-only classification with source audit and date-separated validation."""
import hashlib
import json
import sys
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.base import clone
from sklearn.dummy import DummyClassifier
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.tree import DecisionTreeClassifier

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
from ml.improve_model import metrics
FEATURES = ['rainfall_intensity_mm', 'cumulative_48h_rainfall_mm',
            'temperature_celsius', 'humidity_percent']


def chronological_split(dates, test_fraction=.2):
    unique = np.sort(np.unique(dates))
    # Pick the whole-date boundary closest to 20% of rows, using no labels.
    cutoff = min(unique[1:], key=lambda day: abs(np.mean(dates >= day) - test_fraction))
    train, test = np.flatnonzero(dates < cutoff), np.flatnonzero(dates >= cutoff)
    assert max(dates[train]) < min(dates[test])
    return train, test


def forward_folds(dates, y):
    folds = []
    for day in np.sort(np.unique(dates))[1:]:
        fit, val = np.flatnonzero(dates < day), np.flatnonzero(dates == day)
        if len(fit) >= 15 and len(np.unique(y[fit])) == 2:
            assert max(dates[fit]) < min(dates[val])
            folds.append((fit, val))
    if len(folds) < 2:
        raise ValueError('Insufficient chronological validation folds')
    return folds


def score(y, pred):
    m = metrics(y, pred)
    m['balanced_accuracy'] = (m['recall'] + m['specificity']) / 2
    return m


def main():
    source = ROOT / 'observed_weather'
    output = source / 'training_experiment'
    output.mkdir(exist_ok=True)
    data = pd.read_csv(source / 'water_tests_with_weather.csv')
    audit = pd.read_csv(source / 'source_record_audit.csv')
    merged = data.merge(audit, on=['location_id', 'sample_date', 'bacteriological_exam'], validate='one_to_one')
    supported = merged.audit_status == 'date_and_test_indicator_consistent'
    merged[~supported].to_csv(output / 'records_needing_review.csv', index=False)
    df = merged[supported].sort_values(['sample_date', 'location_id']).reset_index(drop=True)
    assert not df.duplicated(['location_id', 'sample_date']).any()
    X, y, dates = df[FEATURES].to_numpy(), df.target_unsafe.to_numpy(), df.sample_date.to_numpy()
    assert np.isfinite(X).all()
    assert (pd.to_datetime(df.weather_window_end) < pd.to_datetime(df.sample_date)).all()
    train, test = chronological_split(dates)
    folds = forward_folds(dates[train], y[train])
    models = {
        'Majority baseline': DummyClassifier(strategy='most_frequent'),
        'Logistic regression': make_pipeline(StandardScaler(), LogisticRegression(C=1, max_iter=2000, random_state=42)),
        'Decision tree': DecisionTreeClassifier(max_depth=3, min_samples_leaf=4, random_state=42),
    }
    for depth in (3, 6):
        for weight in (None, 'balanced'):
            models[f'Random forest depth={depth} weight={weight}'] = RandomForestClassifier(
                n_estimators=200, max_depth=depth, min_samples_leaf=3,
                class_weight=weight, random_state=42, n_jobs=-1)
    selection = {}
    for name, model in models.items():
        oof = np.full(len(train), np.nan)
        for fit, val in folds:
            fitted = clone(model).fit(X[train][fit], y[train][fit])
            oof[val] = fitted.predict_proba(X[train][val])[:, list(fitted.classes_).index(1)]
        seen = np.isfinite(oof)
        trials = []
        for threshold in ([.5] if name == 'Majority baseline' else [.3, .4, .5, .6, .7]):
            trials.append(dict(threshold=threshold, validation=score(y[train][seen], oof[seen] >= threshold)))
        selection[name] = max(trials, key=lambda t: (t['validation']['balanced_accuracy'], t['validation']['recall']))
    winner = max(selection, key=lambda n: (selection[n]['validation']['balanced_accuracy'], selection[n]['validation']['recall']))
    results = {}
    predictions = df.iloc[test][['location_id', 'sample_date', 'target_unsafe']].copy()
    for name, model in models.items():
        fitted = clone(model).fit(X[train], y[train])
        probability = fitted.predict_proba(X[test])[:, list(fitted.classes_).index(1)]
        pred = probability >= selection[name]['threshold']
        predictions[name] = pred.astype(int)
        results[name] = dict(**selection[name], test=score(y[test], pred))
        if name == winner:
            artifact = output / 'experimental_candidate.joblib'
            joblib.dump(dict(pipeline=fitted, feature_columns=FEATURES, decision_threshold=selection[name]['threshold'],
                             model_name=name, experimental_only=True, label='recorded bacteriological examination failed'), artifact)
            restored = joblib.load(artifact)
            assert np.array_equal(pred, restored['pipeline'].predict_proba(X[test])[:, 1] >= restored['decision_threshold'])
    df['split'] = np.where(np.isin(np.arange(len(df)), test), 'test', 'train')
    df.to_csv(output / 'audited_dataset_with_split.csv', index=False)
    predictions.to_csv(output / 'test_predictions.csv', index=False)
    report = dict(dataset_sha256=hashlib.sha256((source / 'water_tests_with_weather.csv').read_bytes()).hexdigest(),
                  audited_rows=len(df), excluded_pending_review=int((~supported).sum()), features=FEATURES,
                  train_rows=len(train), test_rows=len(test), train_date_range=[dates[train].min(), dates[train].max()],
                  test_date_range=[dates[test].min(), dates[test].max()], test_dates=len(np.unique(dates[test])),
                  test_class_counts={'passed': int((y[test] == 0).sum()), 'failed': int((y[test] == 1).sum())},
                  overlapping_stations=len(set(df.iloc[train].location_id) & set(df.iloc[test].location_id)),
                  folds=[dict(train_rows=len(f), validation_rows=len(v), train_end=dates[train][f].max(),
                              validation_date=dates[train][v][0]) for f, v in folds],
                  selection_rule='Highest pooled forward-validation balanced accuracy, then contaminated recall; no test-based selection.',
                  selected_model=winner, models=results,
                  limitations=['Supporting spreadsheets are not signed lab reports; unresolved records excluded, not corrected.',
                               'Only four prior-day weather features used; all source types are unknown.',
                               'Small date-clustered test set cannot establish reliable forecasting or deployment readiness.',
                               'Reanalysis weather is retrospective estimation, not an archived operational forecast.',
                               'Passed/failed laboratory examination is not a guarantee of drinking-water safety.',
                               'Old synthetic experiment scores are not directly comparable to this dataset.',
                               'Production model and database are unchanged.'])
    (output / 'report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    lines = ['Observed-weather training experiment',
             f"Source-supported records: {len(df)}; records pending review: {(~supported).sum()}.",
             f"Train: {len(train)} records, {dates[train].min()} through {dates[train].max()}.",
             f"Test: {len(test)} records, {dates[test].min()} through {dates[test].max()} ({report['test_dates']} sampling date(s)).",
             f"Test labels: {report['test_class_counts']}", report['selection_rule'],
             f"Selected before test evaluation: {winner}", '']
    for name, result in results.items():
        m = result['test']
        lines.append(f"{name}: accuracy={m['accuracy']:.2%}, precision={m['precision']:.2%}, recall={m['recall']:.2%}, balanced accuracy={m['balanced_accuracy']:.2%}; TN={m['tn']}, FP={m['fp']}, FN={m['fn']}, TP={m['tp']}; threshold={result['threshold']}")
    lines.extend(['', *report['limitations']])
    (output / 'summary.txt').write_text('\n'.join(lines), encoding='utf-8')
    print('\n'.join(lines))


if __name__ == '__main__':
    main()
