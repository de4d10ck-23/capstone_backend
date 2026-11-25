"""Read-only database inventory explaining the historical-weather exclusions."""
import csv
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone

from build_observed_weather_dataset import ROOT, read_all, select_samples
from core.database import get_supabase


def main():
    client = get_supabase()
    locations = read_all(client, 'water_locations', 'id,full_name,barangay,latitude,longitude')
    logs = read_all(client, 'water_status_logs', 'id,location_id,sample_date,bacteriological_exam')
    lookup = {r['id']: r for r in locations}
    eligible, skipped = select_samples(logs, lookup)
    accepted = {(r['location_id'], r['sample_date']) for r in eligible}
    groups = defaultdict(set)
    for r in logs:
        if r.get('bacteriological_exam') in ('passed', 'failed'):
            groups[r['location_id'], r.get('sample_date')].add(r['bacteriological_exam'])
    records = []
    seen = set()
    for r in logs:
        loc = lookup.get(r['location_id'], {})
        key = r['location_id'], r.get('sample_date')
        if r.get('bacteriological_exam') not in ('passed', 'failed'):
            category = 'Excluded: untested or unknown'
        elif len(groups[key]) > 1:
            category = 'Excluded: conflicting station-day results'
        elif key in accepted:
            category = 'Excluded: duplicate station-day result' if key in seen else 'Included'
            seen.add(key)
        else:
            category = 'Excluded: other validation issue'
        records.append(dict(history_id=r['id'], location_id=r['location_id'],
                            source_name=loc.get('full_name') or loc.get('name') or '[Missing source name]',
                            barangay=loc.get('barangay') or '', sample_date=r.get('sample_date') or '',
                            recorded_result=r.get('bacteriological_exam') or 'unknown', category=category))
    records.sort(key=lambda r: (r['barangay'], r['source_name'], r['sample_date'], r['history_id']))
    output = ROOT / 'observed_weather'
    for filename, subset in [('all_history_sources.csv', records),
                             ('excluded_history_sources.csv', [r for r in records if r['category'] != 'Included'])]:
        with (output / filename).open('w', newline='', encoding='utf-8-sig') as f:
            writer = csv.DictWriter(f, fieldnames=list(records[0]))
            writer.writeheader()
            writer.writerows(subset)
    prior = json.loads((output / 'audit.json').read_text())
    counts = Counter(r['category'] for r in records)
    matches_prior = len(logs) == prior['history_rows'] and dict(skipped) == prior['skipped']
    lines = [f"Water-source history inventory, retrieved {datetime.now(timezone.utc).isoformat()}",
             f"History records: {len(records)}; distinct source IDs: {len({r['location_id'] for r in records})}",
             f"Counts match earlier weather audit: {matches_prior}",
             'Names are current water_locations names; records are water_status_logs history entries.', '']
    for category in sorted(counts):
        subset = [r for r in records if r['category'] == category]
        lines.extend([f"{category}: {len(subset)} entries, {len({r['location_id'] for r in subset})} distinct sources"])
        for r in subset:
            lines.append(f"{r['source_name']} | {r['barangay']} | {r['sample_date'] or 'no sample date'} | {r['recorded_result']}")
        lines.append('')
    (output / 'source_names_and_exclusions.txt').write_text('\n'.join(lines), encoding='utf-8')
    print(json.dumps(dict(history_records=len(records), distinct_sources=len({r['location_id'] for r in records}),
                          counts=dict(counts), matches_prior_counts=matches_prior), indent=2))
    for r in records:
        if r['category'] != 'Included':
            print(json.dumps(r, ensure_ascii=True))


if __name__ == '__main__':
    main()
