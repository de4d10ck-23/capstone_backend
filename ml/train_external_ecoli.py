"""Reproducible external-data RF experiment; never changes the production model.

python ml/train_external_ecoli.py --fetch   # public data and weather downloads
python ml/train_external_ecoli.py           # cached data, offline rerun
"""
import argparse
import concurrent.futures
import hashlib
import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
from ml.build_observed_weather_dataset import weather_features, VARIABLES
from ml.train_observed_model import FEATURES, chronological_split, forward_folds, score

OUT = ROOT / 'external_ecoli_experiment'
REVISION = 'c8921c2656f8ccd7b3323b50318985a975f7d8c2'
BASE = f'https://raw.githubusercontent.com/openwashdata/postfloodintervention/{REVISION}/'


def download(url):
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return response.read()
        except Exception:
            if attempt == 3:
                raise
            time.sleep(2 ** (attempt + 1))


def local_label(references, sample_date):
    values = {r['ecoli'].strip().upper() for r in json.loads(references)
              if r['source_date'] == sample_date and r['ecoli'].strip().upper() in ('POSITIVE', 'NEGATIVE')}
    return int(values == {'POSITIVE'}) if len(values) == 1 else None


def prepare(fetch):
    OUT.mkdir(exist_ok=True)
    raw = OUT / 'external_raw.csv'
    for filename, relative in [('external_raw.csv', 'inst/extdata/postfloodintervention.csv'),
                               ('source_processing.R', 'data-raw/data_processing.R'),
                               ('LICENSE.md', 'LICENSE.md')]:
        path = OUT / filename
        if not path.exists():
            if not fetch:
                raise RuntimeError('Missing public source cache; run with --fetch')
            path.write_bytes(download(BASE + relative))
    external = pd.read_csv(raw)
    external['source_row'] = np.arange(len(external)) + 2
    external['sample_date'] = pd.to_datetime(external.date_of_sample, format='%d/%m/%Y', errors='coerce').dt.strftime('%Y-%m-%d')
    external['target_ecoli'] = pd.to_numeric(external.ecoli_mpn_per_100ml, errors='coerce')
    external['exclusion_reason'] = ''
    invalid = (external.sample_date.isna() | external.waterpoint_id.isna()
               | ~external.latitude.between(-90, 90) | ~external.longitude.between(-180, 180)
               | ~external.target_ecoli.ge(0) | external.type_of_sample.ne('Point of collection'))
    external.loc[invalid, 'exclusion_reason'] = 'missing/invalid date, ID, coordinates, result or collection-point type'
    eligible = external[~invalid].copy()
    eligible['target_ecoli'] = eligible.target_ecoli.gt(0).astype(int)
    keys = ['waterpoint_id', 'sample_date']
    conflicts = eligible.groupby(keys).target_ecoli.transform('nunique').gt(1)
    external.loc[eligible.index[conflicts], 'exclusion_reason'] = 'conflicting station-day E. coli labels'
    eligible = eligible[~conflicts]
    duplicates = eligible.duplicated(keys)
    external.loc[eligible.index[duplicates], 'exclusion_reason'] = 'duplicate station-day'
    eligible = eligible[~duplicates].copy()
    eligible['location_id'] = 'MW:' + eligible.waterpoint_id.astype('int64').astype(str)
    external.to_csv(OUT / 'external_row_audit.csv', index=False)
    cache = OUT / 'weather_cache'
    cache.mkdir(exist_ok=True)

    def enrich(row):
        day = date.fromisoformat(row['sample_date'])
        params = dict(latitude=row['latitude'], longitude=row['longitude'],
                      start_date=(day-timedelta(days=2)).isoformat(), end_date=day.isoformat(),
                      daily=','.join(VARIABLES), timezone='Africa/Blantyre', models='era5')
        key = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()
        path = cache / (key + '.json')
        if not path.exists():
            if not fetch:
                raise RuntimeError('Missing weather cache; run with --fetch')
            payload = download('https://archive-api.open-meteo.com/v1/archive?' + urllib.parse.urlencode(params))
            weather_features(json.loads(payload)['daily'], row['sample_date'])
            path.write_bytes(payload)
        return dict(row, **weather_features(json.loads(path.read_text())['daily'], row['sample_date']),
                    weather_timezone='Africa/Blantyre', weather_cache_key=key, origin='Malawi')

    records = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for i, row in enumerate(pool.map(enrich, eligible.to_dict('records')), 1):
            records.append(row)
            if i % 25 == 0:
                print(f'Weather matched: {i}/{len(eligible)}', flush=True)
    ext = pd.DataFrame(records)
    ext.to_csv(OUT / 'external_with_weather.csv', index=False)
    source = ROOT / 'observed_weather'
    local = pd.read_csv(source / 'water_tests_with_weather.csv').merge(
        pd.read_csv(source / 'source_record_audit.csv'),
        on=['location_id', 'sample_date', 'bacteriological_exam'], validate='one_to_one')
    local['target_ecoli'] = [local_label(r.source_references, r.sample_date) if r.audit_status == 'date_and_test_indicator_consistent'
                             else None for r in local.itertuples()]
    local[local.target_ecoli.isna()].to_csv(OUT / 'local_excluded.csv', index=False)
    excluded_local_count = int(local.target_ecoli.isna().sum())
    local = local.dropna(subset=['target_ecoli']).copy()
    local['target_ecoli'] = local.target_ecoli.astype(int)
    local['origin'] = 'Maasin'
    local = local.sort_values(['sample_date', 'location_id']).reset_index(drop=True)
    assert not local.duplicated(['location_id', 'sample_date']).any()
    provenance = dict(source_url=BASE + 'inst/extdata/postfloodintervention.csv', revision=REVISION,
                      citation='Mhango E (2025), postfloodintervention, doi:10.5281/zenodo.15837460',
                      license='CC BY 4.0', raw_sha256=hashlib.sha256(raw.read_bytes()).hexdigest(),
                      external_raw_rows=len(external), external_eligible_rows=len(ext),
                      external_class_counts=ext.target_ecoli.value_counts().to_dict(),
                      external_exclusions=external.exclusion_reason.value_counts().to_dict(),
                      local_rows=len(local), local_excluded_rows=excluded_local_count,
                      local_input_sha256={name: hashlib.sha256((source/name).read_bytes()).hexdigest()
                                          for name in ['water_tests_with_weather.csv', 'source_record_audit.csv']},
                      date_convention='DD/MM/YYYY, explicitly specified by publisher processing code',
                      target='E. coli detected (1) versus not detected/reported zero (0), not overall potability')
    (OUT / 'provenance.json').write_text(json.dumps(provenance, indent=2))
    return local, ext, provenance


def train(local, external, provenance, include_external=True, extra_limitations=None, target_column='target_ecoli'):
    X, y, dates = local[FEATURES].to_numpy(), local[target_column].to_numpy(), local.sample_date.to_numpy()
    EX, EY = external[FEATURES].to_numpy(), external[target_column].to_numpy()
    assert np.isfinite(X).all() and np.isfinite(EX).all()
    for frame in [local, external]:
        assert (pd.to_datetime(frame.weather_window_end) < pd.to_datetime(frame.sample_date)).all()
    fit_idx, test_idx = chronological_split(dates)
    folds = forward_folds(dates[fit_idx], y[fit_idx])
    if include_external:
        assert external.sample_date.max() < dates[fit_idx].min()
    selections, models = {}, {}

    def fit(indices, params, ext_weight):
        xx, yy = X[indices], y[indices]
        weights = np.ones(len(indices))
        if ext_weight:
            xx, yy = np.concatenate([xx, EX]), np.concatenate([yy, EY])
            weights = np.concatenate([weights, np.full(len(EY), ext_weight)])
        return RandomForestClassifier(n_estimators=200, min_samples_leaf=3, random_state=42,
                                      n_jobs=-1, **params).fit(xx, yy, sample_weight=weights)

    arms = [('local_only', [0]), ('local_plus_external', [.25, 1.0])] if include_external else [('local_only', [0])]
    for arm, weights in arms:
        trials = []
        for depth in [3, 6]:
            for class_weight in [None, 'balanced']:
                params = dict(max_depth=depth, class_weight=class_weight)
                for weight in weights:
                    oof = np.full(len(fit_idx), np.nan)
                    for f, v in folds:
                        model = fit(fit_idx[f], params, weight)
                        oof[v] = model.predict_proba(X[fit_idx[v]])[:, list(model.classes_).index(1)]
                    seen = np.isfinite(oof)
                    for threshold in [.3, .4, .5, .6, .7]:
                        trials.append(dict(parameters=params, external_weight=weight, threshold=threshold,
                                           validation=score(y[fit_idx][seen], oof[seen] >= threshold)))
        chosen = max(trials, key=lambda t: (t['validation']['balanced_accuracy'], t['validation']['recall']))
        selections[arm] = dict(chosen, trials=trials)
        models[arm] = fit(fit_idx, chosen['parameters'], chosen['external_weight'])
        print(f'{arm}: selected on forward validation', flush=True)
    # Both arms are locked before inspecting test outcomes.
    predictions = local.iloc[test_idx][['location_id', 'sample_date', target_column]].copy()
    for arm, model in models.items():
        chosen = selections[arm]
        prob = model.predict_proba(X[test_idx])[:, list(model.classes_).index(1)]
        pred = prob >= chosen['threshold']
        chosen['test'] = score(y[test_idx], pred)
        predictions[arm + '_probability'] = prob
        predictions[arm + '_prediction'] = pred.astype(int)
        artifact = dict(pipeline=model, feature_columns=FEATURES, decision_threshold=chosen['threshold'],
                        target=provenance['target'], experimental_only=True, production_compatible=False,
                        external_rows=len(external) if arm == 'local_plus_external' else 0,
                        training_local_rows=len(fit_idx), provenance=provenance)
        path = OUT / (arm + '.joblib')
        joblib.dump(artifact, path)
        restored = joblib.load(path)
        assert np.allclose(prob, restored['pipeline'].predict_proba(X[test_idx])[:, 1])
    local['split'] = 'train'
    local.loc[test_idx, 'split'] = 'test'
    local.to_csv(OUT / 'local_dataset_with_split.csv', index=False)
    external['split'] = 'train'
    pd.concat([local, external], ignore_index=True).to_csv(OUT / 'combined_dataset_with_split.csv', index=False)
    predictions.to_csv(OUT / 'test_predictions.csv', index=False)
    limitations = [
        'Experimental E. coli detection model; not the application broader passed/failed target or a safety probability.',
        'Local supporting spreadsheets are not signed laboratory reports; missing E. coli/date evidence excluded.',
        'External field E. coli estimates and local qualitative results may differ in method and detection limit.',
        'Malawi post-flood intervention population differs from Maasin; source types are not harmonized.',
        'Only prior-day air temperature/humidity and prior 1/2-day rainfall used; no hazard weights or lab predictors.',
        'Weather is ERA5 reanalysis in each country local timezone, not an archived operational forecast.',
        'Small date-clustered local evaluation; these local data have appeared in prior experiments, so this is not a pristine final test.',
        'Hyperparameters and external row weight selected on local forward validation, not test scores.',
        'Production model and database unchanged. Further prospective local testing is needed.'
    ]
    if extra_limitations is not None:
        limitations = extra_limitations
    negative_name, positive_name = provenance.get('class_names', ['not_detected', 'detected'])
    report = dict(provenance=provenance, features=FEATURES, local_train=len(fit_idx), local_test=len(test_idx),
                  test_date_range=[dates[test_idx].min(), dates[test_idx].max()],
                  test_class_counts={negative_name: int((y[test_idx]==0).sum()), positive_name: int((y[test_idx]==1).sum())},
                  overlapping_stations=len(set(local.iloc[fit_idx].location_id) & set(local.iloc[test_idx].location_id)),
                  validation_folds=[dict(train_rows=len(f), validation_rows=len(v), validation_date=dates[fit_idx[v]][0]) for f,v in folds],
                  models=selections, limitations=limitations)
    (OUT / 'report.json').write_text(json.dumps(report, indent=2))
    lines = [provenance.get('experiment_title', 'External E. coli RF experiment'), f'Local: {len(local)} eligible, {len(fit_idx)} training, {len(test_idx)} test.',
             f'External: {len(external)} eligible training records. Classes: {provenance["external_class_counts"]}',
             f'Test dates: {report["test_date_range"]}. Classes: {report["test_class_counts"]}', '']
    for arm, result in selections.items():
        m = result['test']
        lines.append(f'{arm}: accuracy={m["accuracy"]:.2%}, recall={m["recall"]:.2%}, specificity={m["specificity"]:.2%}, balanced accuracy={m["balanced_accuracy"]:.2%}; TN={m["tn"]}, FP={m["fp"]}, FN={m["fn"]}, TP={m["tp"]}; threshold={result["threshold"]}, external weight={result["external_weight"]}')
    lines.extend(['', *limitations])
    (OUT / 'summary.txt').write_text('\n'.join(lines))
    print('\n'.join(lines), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--fetch', action='store_true')
    args = parser.parse_args()
    train(*prepare(args.fetch))
