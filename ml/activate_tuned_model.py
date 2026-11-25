"""Install the explicitly selected historical candidate with backup and honest metadata."""
import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.metrics import confusion_matrix

ROOT = Path(__file__).resolve().parent


def main():
    source = ROOT / 'improvement_experiment/historical_split_candidate.joblib'
    payload = joblib.load(source)
    report = json.loads((source.parent / 'report.json').read_text())
    historical = report['protocols']['historical_split']
    model = payload['pipeline']
    assert model.n_features_in_ == len(payload['feature_columns']) == 7
    assert list(model.classes_) == [0, 1]
    assert payload['decision_threshold'] == historical['selected']['threshold'] == .5
    for key, value in historical['selected']['parameters'].items():
        assert model.get_params()[key] == value
    predictions = pd.read_csv(source.parent / 'historical_split_predictions.csv')
    cm = confusion_matrix(predictions.actual, predictions.candidate, labels=[0, 1])
    assert cm.tolist() == [[27, 14], [12, 91]]
    test = dict(historical['candidate'], confusion_matrix=cm.tolist(), f1_score=182/208)
    importances = [dict(feature=name, importance=float(value), percentage=round(float(value)*100, 2))
                   for name,value in sorted(zip(payload['feature_columns'], model.feature_importances_), key=lambda x:x[1], reverse=True)]
    caveats = report['caveats'] + [
        'Historical pre-cleanup candidate; generated training data included development-source scenarios.',
        '144 previously inspected simulated test rows; not measured real-world accuracy.',
        'App neutralizes legacy hazard inputs and adds separate hazard weights and category thresholds.',
        'No retraining performed during activation. Existing saved forecasts are not regenerated.'
    ]
    now = datetime.now(timezone.utc)
    payload.update(model_type='RandomForestClassifier', model_version='tuned-historical-simulation-v1',
                   activated_at=now.isoformat(), trained_at=None, hyperparameters=model.get_params(),
                   test_metrics=test, feature_importance=importances, evaluation_caveats=caveats,
                   evaluation_scope='historical_synthetic_precleanup_base_rf',
                   source_artifact_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    metrics = dict(study='Tuned historical simulation Random Forest', timestamp=now.isoformat(),
                   total_samples=720, feature_count=7, features=payload['feature_columns'],
                   cross_validation_5fold={}, held_out_test_metrics={'Random Forest (Proposed Ensemble)': test},
                   feature_importances=importances, evaluation_scope=payload['evaluation_scope'],
                   evaluation_threshold=.5, caveats=caveats, train_rows=576, test_rows=144,
                   grouped_validation_selection=historical['selected']['validation'])
    backup = ROOT / 'model_backups' / now.strftime('%Y%m%dT%H%M%S%fZ')
    backup.mkdir(parents=True)
    for name in ['water_quality_model.pkl', 'model_evaluation_metrics.json']:
        path = ROOT / name
        if path.exists():
            shutil.copy2(path, backup / name)
    tmp_model = ROOT / 'water_quality_model.pending.pkl'
    joblib.dump(payload, tmp_model)
    restored = joblib.load(tmp_model)
    probes = [[0,0,0,0,27,70,0], [0,0,20,40,28,80,1], [0,0,100,160,26,95,2]]
    np.testing.assert_allclose(restored['pipeline'].predict_proba(probes), model.predict_proba(probes))
    tmp_metrics = ROOT / 'model_evaluation_metrics.pending.json'
    tmp_metrics.write_text(json.dumps(metrics, indent=2))
    os.replace(tmp_metrics, ROOT / 'model_evaluation_metrics.json')
    os.replace(tmp_model, ROOT / 'water_quality_model.pkl')
    manifest = dict(backup=str(backup), model_version=payload['model_version'], activated_at=now.isoformat(),
                    source_sha256=payload['source_artifact_sha256'], evaluation_scope=payload['evaluation_scope'],
                    caveats=caveats)
    (ROOT / 'active_model_manifest.json').write_text(json.dumps(manifest, indent=2))
    print(json.dumps(manifest, indent=2))


if __name__ == '__main__':
    main()
