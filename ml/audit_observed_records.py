"""Read original XLSX files without modifying them; compare dates and E. coli indicators."""
import json
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}


def match_sources(row, sources):
    matches = [r for r in sources if abs(r['latitude'] - row['latitude']) <= .00001
               and abs(r['longitude'] - row['longitude']) <= .00001]
    def normalize(s):
        s = re.sub(r'^\s*[a-z]\.\s*', '', str(s).casefold())
        s = re.sub(r'\(\s*1\s*sample\s*\)', '', s)
        return re.sub(r'[^\w]+', '', s)
    name = row.get('source_name', row.get('full_name', ''))
    exact = [r for r in matches if name and normalize(r['source_name']) == normalize(name)]
    if exact:
        return exact
    if matches:
        distance = lambda r: (r['latitude'] - row['latitude']) ** 2 + (r['longitude'] - row['longitude']) ** 2
        nearest = min(map(distance, matches))
        return [r for r in matches if abs(distance(r) - nearest) < 1e-16]
    return []


def parse_date(value):
    value = str(value).strip()
    try:
        serial = float(value)
        if 40000 < serial < 60000:
            return (datetime(1899, 12, 30) + timedelta(days=serial)).date().isoformat()
    except ValueError:
        pass
    value = re.sub(r'\s+', ' ', value.replace('.', '').replace(',', ' ')).strip()
    for fmt in ('%d %b %Y', '%d %B %Y', '%d/%m/%Y', '%Y-%m-%d', '%m/%d/%Y', '%b %d %Y', '%B %d %Y'):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def source_rows(path):
    with zipfile.ZipFile(path) as z:
        strings = []
        if 'xl/sharedStrings.xml' in z.namelist():
            strings = [''.join(si.itertext()) for si in ET.fromstring(z.read('xl/sharedStrings.xml'))]
        for sheet in sorted(n for n in z.namelist() if re.fullmatch(r'xl/worksheets/sheet\d+.xml', n)):
            headers = None
            for row in ET.fromstring(z.read(sheet)).findall('m:sheetData/m:row', NS):
                cells = {}
                for cell in row:
                    col = re.sub(r'\d+', '', cell.attrib['r'])
                    value = cell.find('m:v', NS)
                    text = value.text if value is not None else ''.join(cell.itertext())
                    cells[col] = strings[int(text)] if cell.attrib.get('t') == 's' else text
                if headers is None:
                    headers = {col: re.sub(r'\s+', ' ', str(value).strip().lower()).replace('e- coli', 'e-coli') for col, value in cells.items()}
                    continue
                record = {headers.get(col, col): value for col, value in cells.items()}
                try:
                    lat, lon = float(record['latitude']), float(record['longitude'])
                except (ValueError, KeyError, TypeError):
                    continue
                ecoli = str(record.get('e-coli', '')).strip().upper()
                coliform = str(record.get('coliform bacteria', record.get('coliform', ''))).strip().upper()
                exam = str(record.get('bacteriological examination', '')).strip().upper()
                supported = None
                if exam in ('PASSED', 'FAILED'):
                    supported = int(exam == 'FAILED')
                elif 'POSITIVE' in (ecoli, coliform):
                    supported = 1
                elif ecoli == 'NEGATIVE' and coliform in ('', 'NEGATIVE'):
                    supported = 0
                yield dict(latitude=lat, longitude=lon, source_date=parse_date(record.get('date', '')),
                           source_date_raw=record.get('date', ''),
                           source_name=record.get('fullname', record.get('full name', '')),
                           ecoli=ecoli, coliform=coliform, exam=exam, supported_label=supported,
                           source_file=path.name, source_sheet=sheet, source_row=row.attrib['r'])


def main():
    sources = [r for p in sorted((ROOT.parents[2] / 'Water_Sources').glob('*.xlsx')) for r in source_rows(p)]
    data = pd.read_csv(ROOT / 'observed_weather/water_tests_with_weather.csv')
    names = pd.read_csv(ROOT / 'observed_weather/all_history_sources.csv').drop_duplicates('location_id').set_index('location_id').source_name
    data['source_name'] = data.location_id.map(names)
    results = []
    for row in data.to_dict('records'):
        matches = match_sources(row, sources)
        same_date = [r for r in matches if r['source_date'] == row['sample_date']]
        indicators = {r['supported_label'] for r in same_date if r['supported_label'] is not None}
        if not matches:
            status = 'no_coordinate_match'
        elif not same_date:
            status = 'sample_date_not_in_source'
        elif indicators == {row['target_unsafe']}:
            status = 'date_and_test_indicator_consistent'
        else:
            status = 'test_indicator_disagrees_or_is_unknown'
        results.append(dict(location_id=row['location_id'], sample_date=row['sample_date'],
                            source_name=row['source_name'],
                            bacteriological_exam=row['bacteriological_exam'], audit_status=status,
                            source_references=json.dumps(same_date or matches)))
    audit = pd.DataFrame(results)
    output = ROOT / 'observed_weather'
    audit.to_csv(output / 'source_record_audit.csv', index=False)
    counts = audit.audit_status.value_counts().to_dict()
    summary = dict(source_rows_with_decimal_coordinates=len(sources), records=len(data), counts=counts,
                   caveat='Location/date/test-indicator consistency is supporting evidence, not verification of signed laboratory reports. Names disambiguate colocated sources; nearest coordinates break non-exact-name ties. No database records corrected.')
    (output / 'source_audit_summary.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main()
