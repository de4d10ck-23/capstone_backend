"""All confirmed local status labels, with external E. coli proxy sensitivity arm.

This deliberately tests non-equivalent labels. It is not a validated common
safe/contaminated dataset and must not be promoted as a water-safety model.
Run offline: python ml/train_status_with_external.py
"""
import hashlib
import json
import pandas as pd
import train_external_ecoli as experiment


def main():
    root = experiment.ROOT
    local_path = root / 'current_source_experiment/confirmed_current_sources_with_weather.csv'
    external_path = root / 'external_ecoli_experiment/external_with_weather.csv'
    local = pd.read_csv(local_path)
    external = pd.read_csv(external_path)
    assert len(local) == 99 and local.location_id.nunique() == 99
    assert local.current_status.isin(['safe', 'contaminated']).all()
    local['training_label'] = local.current_status.map({'safe': 0, 'contaminated': 1})
    local['label_basis'] = 'confirmed current status'
    external['training_label'] = external.ecoli_mpn_per_100ml.gt(0).astype(int)
    external['label_basis'] = 'E. coli proxy; not equivalent to confirmed safe/contaminated status'
    assert external.ecoli_mpn_per_100ml.notna().all()
    provenance = json.loads((root / 'external_ecoli_experiment/provenance.json').read_text())
    provenance.update(experiment_title='99 local status records plus external proxy-label experiment',
                      target='Local safe=0/contaminated=1; external zero E. coli=0/detected=1 proxy',
                      class_names=['safe', 'contaminated'], local_rows=99, local_excluded_rows=0,
                      local_status_counts=local.current_status.value_counts().to_dict(),
                      label_equivalence_established=False,
                      input_sha256={str(p.name): hashlib.sha256(p.read_bytes()).hexdigest() for p in [local_path, external_path]})
    experiment.OUT = root / 'status_with_external_experiment'
    experiment.OUT.mkdir(exist_ok=True)
    limitations = [
        'All 99 local labels come directly from current_status; PASSED/FAILED fields and local E. coli fields are not used as training labels.',
        'External E. coli zero/detected is a proxy, not an established equivalent to local safe/contaminated status.',
        'This is a mixed-label sensitivity experiment, not a validated pooled safety dataset. Zero E. coli does not certify safety.',
        'External rows: 244 zero and 10 positive observations after 3 incomplete rows excluded.',
        'Four prior-day weather predictors only; hazards and laboratory outcomes are not input features.',
        'Same local chronological test records for both arms; external data are training-only.',
        'Threshold/depth/class weights/external weights selected using local forward validation before test scoring.',
        'Small, previously inspected local test set; results are exploratory and need prospective evaluation.',
        'Local input is the verified saved current-source snapshot, not a fresh database query.',
        'No production model or database changes. Do not deploy this proxy-label model.'
    ]
    experiment.train(local, external, provenance, extra_limitations=limitations, target_column='training_label')
    path = experiment.OUT / 'report.json'
    report = json.loads(path.read_text())
    lines = []
    for arm, result in report['models'].items():
        training = report['local_train'] + (len(external) if arm == 'local_plus_external' else 0)
        test = report['local_test']
        result['training_rows'] = training
        result['testing_rows'] = test
        result['training_percentage'] = training / (training+test)*100
        result['testing_percentage'] = test / (training+test)*100
        lines.append(f'{arm}: {training} training ({result["training_percentage"]:.2f}%), '
                     f'{test} testing ({result["testing_percentage"]:.2f}%). 200 trees, min leaf 3, seed 42, {result["parameters"]}.')
    path.write_text(json.dumps(report, indent=2))
    summary = experiment.OUT / 'summary.txt'
    summary.write_text(summary.read_text()+'\n\n'+'\n'.join(lines))


if __name__ == '__main__':
    main()
