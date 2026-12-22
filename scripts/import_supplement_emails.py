"""Local-only, audited import of explicitly supplied workbook supplements.

Does not call query providers, start a worker or submit mail jobs. Default is
preview; --apply backs up both databases and updates them in one transaction.
"""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
import hashlib
import json
import re
from pathlib import Path
import sqlite3
import sys
import time
from urllib.parse import urlsplit
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import openpyxl
from server import config
from server.steps.broker_directory import _key
from server.steps.contact_quality import _email_ok, has_direct_contact


def dump(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')


def read_workbook(path):
    book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        main = list(book['核查通过记录'].values)
        supplement = list(book['邮箱补充来源'].values)
    finally:
        book.close()
    indexes = {k: main[0].index(k) for k in ('序号', '地址', '网址', '中介姓名', '邮箱')}
    by_seq = {}
    for row in main[1:]:
        seq = row[indexes['序号']]
        if seq in by_seq:
            raise ValueError('主表序号重复，不能确定对应关系')
        by_seq[seq] = {k: row[v] for k, v in indexes.items()}
    result = []
    for number, row in enumerate(supplement[1:], 2):
        source = by_seq.get(row[0])
        if source is None:
            raise ValueError('补充表序号在主表中不存在')
        result.append({'sheet_row': number, 'main': source, 'agent': row[1],
                       'email': str(row[2] or '').strip().lower(), 'url': str(row[3] or '').strip(),
                       'note': str(row[4] or '')})
    return result


def plan_import(rows, records):
    result, seen = [], set()
    for item in rows:
        main = item['main']
        matches = [r for r in records if r['address'] == main['地址'] and r['listing_url'] == main['网址']]
        reasons = []
        record = matches[0] if len(matches) == 1 else None
        if record is None:
            reasons.append('房源网址和地址不能唯一匹配')
        else:
            if record['id'] in seen:
                reasons.append('重复指向同一条记录')
            seen.add(record['id'])
            if not _key(record['agent']) or not (_key(record['agent']) == _key(main['中介姓名']) == _key(item['agent'])):
                reasons.append('联系人姓名不一致')
            if record['conclusion'] != '通过':
                reasons.append('记录当前未通过')
            if record['email'].strip() and record['email'].strip().lower() != item['email']:
                reasons.append('已有不同邮箱，禁止覆盖')
            quality = json.loads(record['quality'] or '{}')
            trace = json.loads(record['email_trace'] or '{}')
            if trace.get('status') == 'conflict' or (quality.get('broker_context') or {}).get('identity_conflict'):
                reasons.append('存在明确的历史联系人冲突')
        if item['email'] != str(main['邮箱'] or '').strip().lower():
            reasons.append('主表邮箱与补充表不一致')
        # Titles in a display name do not turn a consistently mapped person
        # into a company. This is only a format check, never ownership proof.
        person = re.split(r'[（(,，]', str(item['agent'] or ''))[0].strip()
        person = re.sub(r'(?i)\s+(?:Ph\.?D\.?|MBA|CCIM|SIOR)$', '', person).strip()
        if not _email_ok(item['email']) or not has_direct_contact(person, '', item['email']):
            reasons.append('邮箱格式无效或不是具名个人渠道')
        parsed = urlsplit(item['url'])
        if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password:
            reasons.append('缺少有效来源链接')
        state = 'skipped' if reasons else 'existing' if record['email'].strip() else 'ready'
        result.append({**item, 'record_id': record['id'] if record else None, 'state': state, 'reasons': reasons})
    return result


def execute(workbook, output, apply=False):
    rows = read_workbook(workbook)
    dbpath = Path(config.DB_PATH)
    poolpath = config.DATA_DIR / 'email_pool.sqlite3'
    with closing(sqlite3.connect(dbpath, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        records = [dict(r) for r in db.execute('SELECT * FROM records')]
        plan = plan_import(rows, records)
        if not apply:
            print(json.dumps({'counts': dict(Counter(r['state'] for r in plan)),
                              'skipped': [r for r in plan if r['state'] == 'skipped']}, ensure_ascii=True))
            return
        output.mkdir(parents=True, exist_ok=False)
        with closing(sqlite3.connect(output / 'app.before.sqlite3')) as backup:
            db.backup(backup)
        with closing(sqlite3.connect(poolpath)) as pooldb, closing(sqlite3.connect(output / 'pool.before.sqlite3')) as backup:
            pooldb.backup(backup)
        stamp = datetime.now().astimezone().isoformat()
        workbook_hash = hashlib.sha256(workbook.read_bytes()).hexdigest()
        db.execute('ATTACH DATABASE ? AS pool', (str(poolpath),))
        try:
            db.execute('BEGIN IMMEDIATE')
            setting = json.loads(db.execute('SELECT value FROM pool.settings WHERE id=1').fetchone()[0])
            if setting['enabled']:
                raise RuntimeError('自动推送已开启；导入已取消')
            fresh = [dict(r) for r in db.execute('SELECT * FROM records')]
            if fresh != records:
                raise RuntimeError('预检后记录发生变化；导入已取消')
            pool_before = db.execute('SELECT COUNT(*) FROM pool.emails').fetchone()[0]
            original = {r['id']: r for r in records}
            for item in plan:
                if item['state'] != 'ready':
                    continue
                row = original[item['record_id']]
                quality = json.loads(row['quality'] or '{}')
                provenance = {'source': '用户提供表格', 'kind': '表格对应核对，未联网核验',
                              'url': item['url'], 'score': 0, 'imported_at': stamp,
                              'workbook': workbook.name, 'workbook_sha256': workbook_hash,
                              'sheet': '邮箱补充来源', 'sheet_row': item['sheet_row'],
                              'main_sequence': item['main']['序号'], 'note': item['note']}
                quality.setdefault('contacts', {})['email'] = provenance
                quality['email_import'] = {**provenance, 'previous_trace': json.loads(row['email_trace'] or '{}')}
                channels = quality.setdefault('contact_channels', [])
                if '邮箱' not in channels:
                    channels.append('邮箱')
                missing = quality.get('missing')
                if isinstance(missing, list) and '邮箱' in missing:
                    missing.remove('邮箱')
                    quality['filled'] = quality.get('filled', 0) + 1
                trace = {'at': stamp, 'status': 'unverified', 'ms': 0,
                         'steps': [{'name': '用户表格：房源网址、地址和联系人对应核对（未联网核验）',
                                    'status': 'ok', 'ms': 0, 'cached': False}]}
                db.execute('UPDATE records SET email=?,quality=?,email_trace=? WHERE id=?',
                           (item['email'], json.dumps(quality, ensure_ascii=False),
                            json.dumps(trace, ensure_ascii=False), row['id']))
            now = time.time()
            for item in plan:
                if item['state'] in ('ready', 'existing'):
                    db.execute('INSERT OR IGNORE INTO pool.emails(email,token,created_at,updated_at) VALUES(?,?,?,?)',
                               (item['email'], uuid.uuid4().hex, now, now))
            count = db.execute('SELECT COUNT(*) FROM pool.emails').fetchone()[0]
            summary = {'at': stamp, 'workbook_sha256': workbook_hash,
                       'counts': dict(Counter(r['state'] for r in plan)),
                       'imported_unique_emails': len({r['email'] for r in plan if r['state'] == 'ready'}),
                       'pool_before': pool_before, 'pool_after': count, 'auto_push': False}
            dump(output / 'before_records.json', [original[r['record_id']] for r in plan if r['state'] == 'ready'])
            dump(output / 'report.json', {'summary': summary, 'records': plan})
            db.commit()
        except Exception:
            db.rollback()
            raise
    print(json.dumps(summary, ensure_ascii=True))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workbook', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    execute(args.workbook, args.output, args.apply)
