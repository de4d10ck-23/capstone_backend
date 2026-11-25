"""Reconcile all current sources separately from the dated training history."""
import csv
import json
from collections import Counter
from audit_observed_records import ROOT, source_rows, match_sources


def main():
    output = ROOT / 'observed_weather'
    sources = [r for p in sorted((ROOT.parents[2] / 'Water_Sources').glob('*.xlsx')) for r in source_rows(p)]
    current = json.loads((output / 'current_sources_for_audit.json').read_text())
    results = []
    for row in current:
        matches = match_sources(row, sources)
        dated = [r for r in matches if r['source_date'] == row['sample_date']]
        evidence = {r['supported_label'] for r in dated if r['supported_label'] is not None}
        all_evidence = {r['supported_label'] for r in matches if r['supported_label'] is not None}
        if row['status'] == 'unknown':
            finding = 'unknown_but_source_has_test_indicator' if evidence else 'unknown_without_matching_dated_result'
        else:
            expected = 1 if row['status'] == 'contaminated' else 0
            if evidence == {expected}:
                finding = 'current_status_and_date_supported'
            elif not dated and all_evidence == {expected}:
                finding = 'indicator_agrees_but_date_differs'
            elif not matches:
                finding = 'no_source_location_match'
            else:
                finding = 'test_indicator_missing_or_disagrees'
        results.append(dict(source_name=row['full_name'], barangay=row['barangay'], location_id=row['id'],
                            current_status=row['status'], current_sample_date=row['sample_date'], finding=finding,
                            evidence=json.dumps(dated or matches, ensure_ascii=False)))
    results.sort(key=lambda r: (r['finding'], r['barangay'], r['source_name']))
    with (output / 'all_current_sources_recheck.csv').open('w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=list(results[0]))
        writer.writeheader()
        writer.writerows(results)
    history = json.loads((output / 'source_audit_summary.json').read_text())
    summary = dict(current_sources=len(current), current_status_counts=dict(Counter(r['status'] for r in current)),
                   current_findings=dict(Counter(r['finding'] for r in results)), history_audit=history,
                   correction='Prior 69/31 audit superseded: comma-free dates and decimal Excel serial dates were parsed incorrectly.',
                   limitation='Supporting spreadsheet consistency only; no database status or sampling date has been changed.')
    (output / 'full_recheck_summary.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    lines = [summary['correction'], summary['limitation'], '', 'CURRENT SOURCES',
             json.dumps(summary['current_status_counts']), json.dumps(summary['current_findings']), '',
             'DATED HISTORY RECORDS', json.dumps(history['counts']), '', 'CURRENT SOURCES NEEDING REVIEW']
    for r in results:
        if r['finding'] not in ('current_status_and_date_supported', 'unknown_without_matching_dated_result'):
            refs = json.loads(r['evidence'])
            lines.append(f"{r['source_name']} ({r['barangay']}): {r['current_status']}, {r['current_sample_date']}; {r['finding']}")
            for ref in refs:
                lines.append(f"  {ref['source_file']} {ref['source_sheet']} row {ref['source_row']}: date={ref['source_date_raw']}; E.coli={ref['ecoli']}; coliform={ref['coliform']}; exam={ref['exam']}")
    (output / 'full_recheck_summary.txt').write_text('\n'.join(lines), encoding='utf-8')
    print('\n'.join(lines))


if __name__ == '__main__':
    main()
