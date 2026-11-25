"""Evaluate verified current dates: all 99 status labels, plus compatible E. coli subset.

Uses the saved current-source snapshot, not stale historical-log sampling dates.
No database writes or production model changes. Run with --fetch for missing weather.
"""
import argparse
import hashlib
import json
import urllib.parse
from datetime import date, timedelta

import pandas as pd

import train_external_ecoli as experiment
from train_external_ecoli import ROOT, FEATURES, local_label, download, weather_features, VARIABLES
from audit_observed_records import source_rows, match_sources

OUT = ROOT / 'current_source_experiment'


def main(fetch=False):
    OUT.mkdir(exist_ok=True)
    current_path = ROOT / 'observed_weather/current_sources_for_audit.json'
    current = json.loads(current_path.read_text())
    sources = [r for path in sorted((ROOT.parents[2] / 'Water_Sources').glob('*.xlsx')) for r in source_rows(path)]
    cache = ROOT / 'observed_weather/cache'
    cache.mkdir(exist_ok=True)
    rows = []
    for record in current:
        if record['status'] not in ('safe', 'contaminated'):
            continue
        matches = [r for r in match_sources(record, sources) if r['source_date'] == record['sample_date']]
        expected = int(record['status'] == 'contaminated')
        assert {r['supported_label'] for r in matches if r['supported_label'] is not None} == {expected}, record['full_name']
        day = date.fromisoformat(record['sample_date'])
        params = dict(latitude=float(record['latitude']), longitude=float(record['longitude']),
                      start_date=(day-timedelta(days=2)).isoformat(), end_date=day.isoformat(),
                      daily=','.join(VARIABLES), timezone='Asia/Manila', models='era5')
        key = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()
        path = cache / (key+'.json')
        if not path.exists():
            if not fetch:
                raise RuntimeError('Missing weather cache: run with --fetch')
            payload = download('https://archive-api.open-meteo.com/v1/archive?' + urllib.parse.urlencode(params))
            weather_features(json.loads(payload)['daily'], record['sample_date'])
            path.write_bytes(payload)
        rows.append(dict(location_id=record['id'], source_name=record['full_name'],
                         sample_date=record['sample_date'], latitude=record['latitude'], longitude=record['longitude'],
                         current_status=record['status'], target_status=expected,
                         target_ecoli=local_label(json.dumps(matches), record['sample_date']),
                         source_references=json.dumps(matches), origin='Maasin', weather_timezone='Asia/Manila',
                         weather_cache_key=key, **weather_features(json.loads(path.read_text())['daily'], record['sample_date'])))
    local = pd.DataFrame(rows).sort_values(['sample_date', 'location_id']).reset_index(drop=True)
    local.to_csv(OUT / 'confirmed_current_sources_with_weather.csv', index=False)
    local[local.target_ecoli.isna()].to_csv(OUT / 'confirmed_status_without_explicit_ecoli.csv', index=False)
    ext_dir = ROOT / 'external_ecoli_experiment'
    external = pd.read_csv(ext_dir / 'external_with_weather.csv')
    provenance = json.loads((ext_dir / 'provenance.json').read_text())
    provenance.update(current_snapshot_sha256=hashlib.sha256(current_path.read_bytes()).hexdigest(),
                      current_source_records=len(local), current_status_counts=local.current_status.value_counts().to_dict(),
                      source_files_sha256={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((ROOT.parents[2]/'Water_Sources').glob('*.xlsx'))},
                      current_date_method='Current snapshot sampling date rechecked against original spreadsheets; history dates not used.')
    # A: Preserve all confirmed statuses. No incompatible external labels in this arm.
    broad = local.copy()
    broad['target_ecoli'] = broad.target_status  # generic binary response expected by shared trainer
    empty = external.iloc[:0].copy()
    experiment.OUT = OUT / 'all_99_status_model'
    experiment.OUT.mkdir(exist_ok=True)
    broad_provenance = dict(provenance, experiment_title='All confirmed current sources: bacteriological status RF',
                            target='Recorded safe/passed (0) versus contaminated/failed (1); not E. coli-specific',
                            local_rows=len(broad), local_excluded_rows=0, external_eligible_rows=0, external_class_counts={}, class_names=['safe_passed', 'contaminated_failed'],
                            external_usage='No external observations used: broader status outcome is not equivalent to external E. coli alone.')
    experiment.train(broad, empty, broad_provenance, include_external=False, extra_limitations=[
        'All confirmed current records retained; target is recorded bacteriological status, not E. coli detection specifically.',
        'Shared trainer target_ecoli column denotes the generic response here: use target_status/current_status for interpretation.',
        'No external records used in this arm because broader PASSED/FAILED cannot be equated to E. coli absence/presence.',
        'Weather-only retrospective experiment, not a safety certification or operational forecast validation.',
        'Small clustered test set drawn from previously inspected data; further prospective evaluation needed.',
        'Current source snapshot rechecked against supporting spreadsheets, not signed laboratory reports or a fresh live DB query.',
        'Hyperparameters and threshold chosen on local forward validation; production model and database unchanged.'
    ])
    # B: Harmonize only explicitly documented E. coli results.
    compatible = local.dropna(subset=['target_ecoli']).copy().reset_index(drop=True)
    compatible['target_ecoli'] = compatible.target_ecoli.astype(int)
    experiment.OUT = OUT / 'compatible_external_model'
    experiment.OUT.mkdir(exist_ok=True)
    ecoli_provenance = dict(provenance, local_rows=len(compatible), local_excluded_rows=len(local)-len(compatible),
                            experiment_title='Current-date E. coli RF: local versus local plus external')
    experiment.train(compatible, external, ecoli_provenance)
    summaries = []
    for folder in ['all_99_status_model', 'compatible_external_model']:
        report = json.loads((OUT / folder / 'report.json').read_text())
        summaries.append((OUT / folder / 'summary.txt').read_text())
        for arm, result in report['models'].items():
            n_ext = len(external) if arm == 'local_plus_external' else 0
            n_train, n_test = report['local_train']+n_ext, report['local_test']
            result['training_rows'] = n_train
            result['testing_rows'] = n_test
            result['training_percentage'] = 100*n_train/(n_train+n_test)
            result['testing_percentage'] = 100*n_test/(n_train+n_test)
            summaries.append(f'{folder}/{arm}: {n_train} training ({result["training_percentage"]:.2f}%), '
                             f'{n_test} testing ({result["testing_percentage"]:.2f}%). '
                             f'RF: 200 trees, minimum leaf 3, seed 42, parameters {result["parameters"]}, '
                             f'threshold {result["threshold"]}, external row weight {result["external_weight"]}.')
        (OUT / folder / 'report.json').write_text(json.dumps(report, indent=2))
    intro = [f'Raw inventory: {len(local)} confirmed local + {provenance["external_raw_rows"]} external = {len(local)+provenance["external_raw_rows"]}.',
             f'External eligible: {len(external)}; confirmed local E. coli subset: {len(compatible)}.',
             f'The {len(local)-len(compatible)} broader-status-only records remain confirmed and are used in the all-local status model.',
             'The two experiments use different targets and test populations: do not rank their accuracy directly.', '']
    (OUT / 'summary.txt').write_text('\n'.join(intro + summaries))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--fetch', action='store_true')
    main(parser.parse_args().fetch)
