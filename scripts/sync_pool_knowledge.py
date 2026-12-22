"""Manually import property-backed pool records, without creating send jobs.

Default is local preview. --apply uploads only to the configured knowledge
import API, then checks the remote export before marking registration complete.
Automatic push must remain disabled throughout this operation.
"""
import argparse
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import httpx
from server import config
from server.email_pool import (Pool, load_remote_knowledge, plan_knowledge_import,
                               property_identity, record_emails)


FIELDS = ('address', 'price', 'agent_name', 'phone', 'property_url')


def record_key(record):
    return tuple(str(record.get(k) or '').strip() for k in FIELDS)


def run(output, apply=False):
    pool = Pool(config.DATA_DIR / 'email_pool.sqlite3', config.DB_PATH)
    settings = pool.settings()
    if settings['enabled']:
        raise RuntimeError('请先关闭自动推送，本操作不会自动切换设置')
    if apply and not (settings['base_url'] and settings['api_key']):
        raise RuntimeError('请先配置服务地址和 API Key')
    pool.collect()
    with pool.db() as db:
        rows = [dict(r) for r in db.execute('SELECT * FROM emails ORDER BY email')]
    payload = {'mode': 'append', 'records': [record for row in rows for record in json.loads(row['records_json'])]}
    summary = {'emails': sum(row['records_json'] != '[]' for row in rows),
               'property_records': len(payload['records']), 'auto_push': False}
    if not apply:
        print(json.dumps(summary))
        return
    output.mkdir(parents=True, exist_ok=False)
    with closing(sqlite3.connect(pool.path)) as db, closing(sqlite3.connect(output / 'pool.before.sqlite3')) as backup:
        db.backup(backup)
    (output / 'source_snapshot.json').write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    with httpx.Client(timeout=30, trust_env=False, follow_redirects=False) as client:
        headers = {'X-API-Key': settings['api_key']}
        exported = load_remote_knowledge(client, settings['base_url'], headers)
        plan = plan_knowledge_import(payload['records'], exported)
        body = {'mode': 'append', 'records': plan['records']}
        encoded = json.dumps(body, ensure_ascii=False, sort_keys=True)
        key = 'pool-knowledge-v3-' + hashlib.sha256(encoded.encode('utf-8')).hexdigest()
        (output / 'request.json').write_text(encoded, encoding='utf-8')
        (output / 'request_meta.json').write_text(json.dumps({'idempotency_key': key,
            'base_url': settings['base_url'], 'at': datetime.now().astimezone().isoformat()}), encoding='utf-8')
        accepted = {'record_count': 0, 'email_count': 0}
        if plan['records']:
            response = client.post(settings['base_url'] + '/api/integrations/knowledge/import',
                                   headers={**headers, 'Idempotency-Key': key}, json=body)
            try:
                accepted = Pool._check(response)
            except Exception:
                raise RuntimeError(f'知识库导入未确认成功：HTTP {response.status_code}；保留原始请求以便使用同一幂等键重试') from None
            exported = load_remote_knowledge(client, settings['base_url'], headers)
        remote = {}
        for record in exported:
            remote.setdefault(property_identity(record), set()).update(record_emails(record))
    verified = {row['email']: all(row['email'] in remote.get(property_identity(record), set())
                 for record in json.loads(row['records_json'])) for row in rows if row['records_json'] != '[]'}
    with pool.db() as db:
        db.execute('BEGIN IMMEDIATE')
        current = json.loads(db.execute('SELECT value FROM settings WHERE id=1').fetchone()[0])
        if current['enabled'] or current['base_url'] != settings['base_url']:
            raise RuntimeError('配置发生变化，远端导入已完成，本地登记待核对')
        marked = 0
        for row in rows:
            if verified.get(row['email']) and row['attempts'] == 0:
                marked += db.execute("UPDATE emails SET registered=1,state='submitted',delivery_json=? "
                    'WHERE email=? AND records_json=? AND attempts=0',
                    (row['records_json'], row['email'], row['records_json'])).rowcount
    summary.update({'remote_response': accepted, 'verified_emails': sum(verified.values()),
                    'uploaded_records': len(plan['records']), 'skipped_existing_associations': plan['skipped_associations'],
                    'metadata_differences_preserved': plan['metadata_differences'], 'ambiguous_records_skipped': len(plan['ambiguous']),
                    'unverified_emails': sum(not value for value in verified.values()),
                    'marked_registered': marked, 'send_jobs_created': 0})
    (output / 'result.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(summary, ensure_ascii=True))
    if not all(verified.values()):
        raise RuntimeError('部分记录未能在远端导出结果中核对，请查看核验结果')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    run(args.output, args.apply)
