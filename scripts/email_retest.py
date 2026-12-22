"""Prepare/compare a bounded email retest without importing workbook answers.

Only prepare writes audit files; the actual run uses the application's locked
email-enrich job API. Comparison uses attachment emails as a benchmark only.
"""
import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import openpyxl
from server import config


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def source_rows():
    with closing(sqlite3.connect(Path(config.DB_PATH).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM records WHERE conclusion='通过'")]


def prepare(workbook, output):
    output.mkdir(parents=True, exist_ok=False)
    book = openpyxl.load_workbook(workbook, read_only=True, data_only=True)
    try:
        main = list(book['核查通过记录'].values)
        supplements = list(book['邮箱补充来源'].values)
    finally:
        book.close()
    header = main[0]
    columns = {key: header.index(key) for key in ('序号', '地址', '网址')}
    by_seq = {r[columns['序号']]: r for r in main[1:]}
    rows = source_rows()
    targets, benchmark = [], []
    for line in supplements[1:]:
        main_row = by_seq[line[0]]
        matches = [r for r in rows if r['address'] == main_row[columns['地址']]
                   and r['listing_url'] == main_row[columns['网址']]]
        if len(matches) != 1:
            raise RuntimeError('Attachment record mapping is missing or ambiguous')
        row = matches[0]
        if row['email'].strip():
            raise RuntimeError('Target already has an email; review scope before running')
        targets.append(row)
        benchmark.append({'record_id': row['id'], 'expected_email': line[2], 'source': line[3]})
    if len({r['id'] for r in targets}) != len(targets):
        raise RuntimeError('Duplicate record mapping')
    write_json(output / 'before.json', targets)
    write_json(output / 'benchmark.json', benchmark)
    expected = ('created_at', 'agent', 'address', 'phone', 'listing_url')
    request = {'records': [{'record_id': r['id'], 'expected': {k: r[k] for k in expected}} for r in targets],
               'dry_run': False, 'allow_paid': True, 'serper_only_paid': True,
               'allow_paid_fallback': False, 'refresh_miss': True}
    write_json(output / 'request.json', request)
    with closing(sqlite3.connect(config.DB_PATH)) as db, closing(sqlite3.connect(output / 'before.sqlite3')) as backup:
        db.backup(backup)
    print(json.dumps({'targets': len(targets), 'audit_directory': str(output)}, ensure_ascii=True))


def compare(output):
    before = json.loads((output / 'before.json').read_text(encoding='utf-8'))
    expected = {r['record_id']: r['expected_email'].strip().lower() for r in
                json.loads((output / 'benchmark.json').read_text(encoding='utf-8'))}
    current = {r['id']: r for r in source_rows()}
    details = []
    for old in before:
        row = current.get(old['id'])
        if not row or any(row[k] != old[k] for k in ('created_at', 'address', 'agent', 'listing_url')):
            raise RuntimeError('Target identity changed; manual comparison required')
        trace = json.loads(row['email_trace'] or '{}')
        details.append({'record_id': row['id'], 'agent': row['agent'], 'email': row['email'],
                        'matches_attachment': bool(row['email']) and row['email'].strip().lower() == expected[row['id']],
                        'expected_email': expected[row['id']], 'status': trace.get('status', 'no_trace'),
                        'trace': trace, 'email_proof': (json.loads(row['quality'] or '{}').get('contacts') or {}).get('email')})
    summary = {'at': datetime.now().astimezone().isoformat(), 'total': len(details),
               'recovered_rows': sum(bool(r['email']) for r in details),
               'recovered_unique_emails': len({r['email'].strip().lower() for r in details if r['email']}),
               'matches_attachment': sum(r['matches_attachment'] for r in details),
               'different_from_attachment': sum(bool(r['email']) and not r['matches_attachment'] for r in details),
               'status_counts': dict(Counter(r['status'] for r in details))}
    write_json(output / 'results.json', {'summary': summary, 'records': details})
    print(json.dumps(summary, ensure_ascii=True))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'compare'))
    parser.add_argument('--workbook', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.action == 'prepare':
        if not args.workbook:
            parser.error('--workbook is required for prepare')
        prepare(args.workbook, args.output)
    else:
        compare(args.output)
