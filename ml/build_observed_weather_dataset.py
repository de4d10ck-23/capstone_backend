"""Join recorded lab outcomes to historical weather without generating labels.

Run from backend: .venv/Scripts/python.exe ml/build_observed_weather_dataset.py
Reads Supabase; writes only local CSV, audit JSON and weather cache.
"""
import asyncio
import csv
import hashlib
import json
import math
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
VARIABLES = ['precipitation_sum', 'temperature_2m_mean', 'relative_humidity_2m_mean']


def weather_features(daily, sample_date):
    day = date.fromisoformat(sample_date)
    expected = [(day - timedelta(days=i)).isoformat() for i in (2, 1, 0)]
    times = daily.get('time', [])
    values = {}
    for field in VARIABLES:
        series = daily.get(field, [])
        for d in expected:
            if d not in times or times.index(d) >= len(series):
                raise ValueError('Incomplete weather dates')
            value = series[times.index(d)]
            if value is None or not math.isfinite(float(value)):
                raise ValueError('Missing weather measurement')
            values[field, d] = float(value)
    rain = [values['precipitation_sum', d] for d in expected]
    if any(v < 0 for v in rain):
        raise ValueError('Invalid precipitation')
    if any(not 0 <= values['relative_humidity_2m_mean', d] <= 100 for d in expected):
        raise ValueError('Invalid humidity')
    return dict(rainfall_intensity_mm=rain[1],
                cumulative_48h_rainfall_mm=rain[0] + rain[1],
                temperature_celsius=values['temperature_2m_mean', expected[1]],
                humidity_percent=values['relative_humidity_2m_mean', expected[1]],
                rainfall_two_days_before_mm=rain[0],
                sample_day_precipitation_mm=rain[2],
                sample_day_temperature_celsius=values['temperature_2m_mean', expected[2]],
                sample_day_humidity_percent=values['relative_humidity_2m_mean', expected[2]],
                weather_window_start=expected[0], weather_window_end=expected[1])


def select_samples(logs, locations):
    skipped = Counter()
    grouped = defaultdict(list)
    for row in logs:
        if row.get('bacteriological_exam') not in ('passed', 'failed'):
            skipped['untested_or_unknown_result'] += 1
            continue
        try:
            day = date.fromisoformat(row.get('sample_date') or '').isoformat()
        except ValueError:
            skipped['missing_or_invalid_sample_date'] += 1
            continue
        if row.get('location_id') not in locations:
            skipped['missing_location'] += 1
            continue
        grouped[row['location_id'], day].append(row)
    samples = []
    for (station, day), rows in grouped.items():
        if len({r['bacteriological_exam'] for r in rows}) != 1:
            skipped['conflicting_station_day_results'] += len(rows)
            continue
        loc = locations[station]
        try:
            lat, lon = float(loc['latitude']), float(loc['longitude'])
            if not math.isfinite(lat) or not math.isfinite(lon) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError()
        except (KeyError, ValueError, TypeError):
            skipped['invalid_coordinates'] += len(rows)
            continue
        skipped['duplicate_station_day_result'] += len(rows) - 1
        samples.append(dict(location_id=station, sample_date=day, latitude=lat, longitude=lon,
                            source_type=loc.get('source_type') or '',
                            bacteriological_exam=rows[0]['bacteriological_exam'],
                            target_unsafe=int(rows[0]['bacteriological_exam'] == 'failed')))
    return samples, skipped


def read_all(client, table, fields):
    result = []
    for start in range(0, 100000, 500):
        page = client.table(table).select(fields).order('id').range(start, start + 499).execute().data
        result.extend(page)
        if len(page) < 500:
            return result
    raise RuntimeError('Pagination safety limit exceeded')


async def main():
    from core.database import get_supabase
    sb = get_supabase()
    locations = read_all(sb, 'water_locations', 'id,latitude,longitude,source_type')
    logs = read_all(sb, 'water_status_logs', 'id,location_id,sample_date,bacteriological_exam')
    samples, skipped = select_samples(logs, {r['id']: r for r in locations})
    output = ROOT / 'observed_weather'
    cache = output / 'cache'
    cache.mkdir(parents=True, exist_ok=True)
    semaphore = asyncio.Semaphore(3)
    failures = []
    async with httpx.AsyncClient(timeout=40) as client:
        async def enrich(sample):
            async with semaphore:
                day = date.fromisoformat(sample['sample_date'])
                params = dict(latitude=sample['latitude'], longitude=sample['longitude'],
                              start_date=(day - timedelta(days=2)).isoformat(), end_date=day.isoformat(),
                              daily=','.join(VARIABLES), timezone='Asia/Manila', models='era5')
                key = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()
                path = cache / f'{key}.json'
                try:
                    if path.exists():
                        data = json.loads(path.read_text(encoding='utf-8'))
                    else:
                        for attempt in range(3):
                            response = await client.get('https://archive-api.open-meteo.com/v1/archive', params=params)
                            if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                                await asyncio.sleep(2 ** (attempt + 1))
                                continue
                            response.raise_for_status()
                            break
                        data = response.json()
                    features = weather_features(data.get('daily', {}), sample['sample_date'])
                    if not path.exists():
                        path.write_text(json.dumps(data), encoding='utf-8')
                    return dict(**sample, **features, weather_source='Open-Meteo ERA5 reanalysis',
                                weather_timezone='Asia/Manila', weather_cache_key=key,
                                label_source='water_status_logs.bacteriological_exam')
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    failures.append(dict(location_id=sample['location_id'], sample_date=sample['sample_date'],
                                         reason=type(exc).__name__))
                    return None
        results = await asyncio.gather(*(enrich(s) for s in samples))
    rows = sorted([r for r in results if r], key=lambda r: (r['sample_date'], r['location_id']))
    if rows:
        with (output / 'water_tests_with_weather.csv').open('w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    report = dict(history_rows=len(logs), eligible_unique_station_days=len(samples),
                  exported_rows=len(rows), skipped=dict(skipped), weather_failures=failures,
                  class_counts=dict(Counter(r['bacteriological_exam'] for r in rows)),
                  distinct_sample_dates=len({r['sample_date'] for r in rows}),
                  notes=['Date is sample_date, never data-entry timestamp.',
                         'Training weather uses the two complete calendar days before sampling in Asia/Manila.',
                         'Sample-day fields are retrospective only; exclude from prospective morning predictions.',
                         'ERA5 reanalysis is gridded historical estimation, not an on-site weather measurement.',
                         'One recorded passed/failed outcome per station/day; untested and conflicting days excluded.',
                         'Current station coordinates/source type used; historical changes require separate verification.',
                         'Recorded passed/failed labels and migrated sample dates require verification against original laboratory records.',
                         'No generated outcomes, weather defaults, or production model changes.'])
    (output / 'audit.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps(report, indent=2))
    if not rows:
        raise RuntimeError('No complete weather-matched records; inspect audit.json')


if __name__ == '__main__':
    asyncio.run(main())
