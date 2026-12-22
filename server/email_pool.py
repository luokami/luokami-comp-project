"""Durable handoff of deduplicated emails and linked properties to MailPilot."""
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

from . import config
from .steps.broker_directory import _key as person_key

log = logging.getLogger(__name__)
router = APIRouter()
_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,63}")
BUSINESS_FIELDS = ('code', 'sequence_no', 'address', 'price', 'area', 'agent_name', 'phone', 'property_url', 'source_name')


def property_identity(record):
    address = ' '.join(str(record.get('address') or '').casefold().split())
    url = urlsplit(str(record.get('property_url') or '').strip())
    link = (url.scheme.lower(), url.netloc.lower(), url.path.rstrip('/'), url.query)
    return (address, link, person_key(record.get('agent_name'))) if address and url.netloc else None


def record_emails(record):
    emails = record.get('emails') or []
    if isinstance(emails, str):
        emails = emails.split(',')
    return {str(email).strip().lower() for email in emails if str(email).strip()}


def load_remote_knowledge(client, base, headers):
    records = []
    for offset in range(0, 100001, 1000):
        response = client.get(base + '/api/integrations/knowledge/export', headers=headers,
                              params={'limit': 1000, 'offset': offset})
        if response.status_code != 200:
            raise RemoteError(response.status_code)
        data = response.json()
        page = data.get('records') if isinstance(data, dict) else None
        if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
            raise ValueError('invalid knowledge export')
        records.extend(page)
        if len(page) < 1000:
            return records
    raise ValueError('knowledge export exceeds limit')


def plan_knowledge_import(local, remote):
    """Skip existing associations; reuse full remote fields to avoid new hashes."""
    index = {}
    for record in remote:
        identity = property_identity(record)
        if identity:
            index.setdefault(identity, []).append(record)
    outgoing, skipped, differences, ambiguous = {}, 0, 0, []
    for record in local:
        matches = index.get(property_identity(record), [])
        emails = record_emails(record)
        existing = set().union(*(record_emails(row) for row in matches)) if matches else set()
        missing = emails - existing
        skipped += len(emails & existing)
        if emails & existing and any(any(str(row.get(k) or '').strip() != str(record.get(k) or '').strip()
                                         for k in ('price', 'agent_name', 'phone'))
                                    for row in matches if emails & record_emails(row)):
            differences += 1
        if not missing:
            continue
        if len(matches) > 1:
            ambiguous.append(record)
            continue
        chosen = matches[0] if matches else record
        fields = {key: str(chosen.get(key) or '').strip() for key in BUSINESS_FIELDS}
        key = json.dumps(fields, ensure_ascii=False, sort_keys=True)
        entry = outgoing.setdefault(key, {**fields, 'emails': []})
        entry['emails'] = sorted(set(entry['emails']) | missing)
    return {'records': list(outgoing.values()), 'skipped_associations': skipped,
            'metadata_differences': differences, 'ambiguous': ambiguous}


class Pool:
    def __init__(self, path, source_path, transport=None):
        self.path, self.source_path = Path(path), source_path
        self.transport = transport
        self.stop_event = threading.Event()
        self.thread = None
        self.collect_error = ''
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL);
                INSERT OR IGNORE INTO settings VALUES(1,'{"enabled":false,"base_url":"","api_key":""}');
                CREATE TABLE IF NOT EXISTS emails(
                    email TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL DEFAULT 'pending', registered INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
                    lease TEXT NOT NULL DEFAULT '', base_url TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL, updated_at REAL NOT NULL);
            """)
            columns = {row['name'] for row in db.execute('PRAGMA table_info(emails)')}
            for name in ('records_json', 'delivery_json'):
                if name not in columns:
                    db.execute(f"ALTER TABLE emails ADD COLUMN {name} TEXT NOT NULL DEFAULT '[]'")
            if 'delivery_json' not in columns:
                db.execute("UPDATE emails SET registered=0 WHERE state<>'submitted'")
            settings = json.loads(db.execute('SELECT value FROM settings WHERE id=1').fetchone()[0])
            settings.pop('account_id', None)
            db.execute('UPDATE settings SET value=? WHERE id=1', (json.dumps(settings),))
            db.execute("UPDATE emails SET state='submitted' WHERE state='pending' AND registered=1 "
                       "AND delivery_json=records_json AND delivery_json<>'[]'")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def settings(self, public=False):
        with self.db() as db:
            value = json.loads(db.execute("SELECT value FROM settings WHERE id=1").fetchone()[0])
        value.pop('account_id', None)
        if public:
            value['api_key_set'] = bool(value.pop('api_key'))
            value['mode'] = 'knowledge_only'
        return value

    def configure(self, data):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = json.loads(db.execute("SELECT value FROM settings WHERE id=1").fetchone()[0])
            old.pop('account_id', None)
            new = {**old, **{k: v for k, v in data.items() if k in old}}
            if not isinstance(new['enabled'], bool):
                raise ValueError('启用选项必须是布尔值')
            for key in ('base_url', 'api_key'):
                if not isinstance(new[key], str):
                    raise ValueError('服务地址和 API Key 必须是字符串')
                new[key] = new[key].strip()
            new['base_url'] = new['base_url'].rstrip('/')
            parsed = urlsplit(new['base_url'])
            if new['base_url'] and (parsed.scheme not in ('http', 'https') or not parsed.hostname
                                    or parsed.username or parsed.password or parsed.query or parsed.fragment):
                raise ValueError('服务地址必须是 http/https 地址，不能含账号、查询参数或片段')
            if any(c in new['api_key'] for c in '\r\n'):
                raise ValueError('API Key 不能含换行')
            if new['enabled'] and not (new['base_url'] and new['api_key']):
                raise ValueError('启用前请填写服务地址和 API Key')
            if old['base_url'] != new['base_url']:
                if db.execute("SELECT 1 FROM emails WHERE attempts>0 AND state<>'submitted' LIMIT 1").fetchone():
                    raise ValueError('有已尝试导入但未完成的邮箱，暂不能切换服务；可先修复原服务或更新 API Key')
                if old['api_key'] and not str(data.get('api_key') or '').strip():
                    raise ValueError('更换服务地址时必须同时填写新 API Key，不能沿用原服务密钥')
            db.execute('UPDATE settings SET value=? WHERE id=1', (json.dumps(new),))
        return self.settings(public=True)

    def collect(self):
        # Read only: no changes to source records or their admission rules.
        source = Path(self.source_path)
        if not source.is_file():
            return 0
        with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            values = db.execute("SELECT email,address,price,agent,phone,listing_url FROM records "
                                "WHERE conclusion='通过' AND email<>''").fetchall()
        now, count = time.time(), 0
        grouped = {}
        for row in values:
            email = str(row['email'] or '').strip().lower()
            if len(email) > 254 or not _EMAIL.fullmatch(email) or '..' in email:
                continue
            local, domain = email.rsplit('@', 1)
            if len(local) > 64 or local.startswith('.') or local.endswith('.') or any(
                len(label) > 63 or label.startswith('-') or label.endswith('-') for label in domain.split('.')
            ):
                continue
            record = {'emails': [email], **{dest: str(row[src] or '').strip() for src, dest in (
                ('address', 'address'), ('price', 'price'), ('agent', 'agent_name'),
                ('phone', 'phone'), ('listing_url', 'property_url'))}}
            encoded = json.dumps(record, ensure_ascii=False, sort_keys=True)
            grouped.setdefault(email, {})[encoded] = record
        with self.db() as db:
            # Update even while paused; no network requests are performed here.
            db.execute("UPDATE emails SET records_json='[]' WHERE attempts=0")
            for email, records in grouped.items():
                payload = json.dumps([records[k] for k in sorted(records)], ensure_ascii=False, sort_keys=True)
                count += db.execute('INSERT OR IGNORE INTO emails(email,token,created_at,updated_at) VALUES(?,?,?,?)',
                                    (email, uuid.uuid4().hex, now, now)).rowcount
                db.execute('UPDATE emails SET records_json=? WHERE email=?', (payload, email))
            # Unattempted work can follow edits. Attempted work retains its exact
            # delivery snapshot so retries never change an idempotent request.
            db.execute("UPDATE emails SET registered=0,delivery_json='[]',state='pending',base_url='',next_at=0,error='' "
                       "WHERE state='submitted' AND delivery_json<>records_json")
            db.execute("UPDATE emails SET registered=0,delivery_json='[]' "
                       "WHERE attempts=0 AND delivery_json<>records_json")
        return count

    def status(self, state='', offset=0, limit=50):
        if state not in ('', 'pending', 'processing', 'submitted', 'blocked'):
            raise ValueError('无效的状态筛选')
        where, args = (' WHERE state=?', [state]) if state else ('', [])
        with self.db() as db:
            counts = dict(db.execute('SELECT state,COUNT(*) FROM emails GROUP BY state').fetchall())
            total = db.execute('SELECT COUNT(*) FROM emails' + where, args).fetchone()[0]
            rows = db.execute('SELECT email,state,registered,attempts,error,created_at,updated_at '
                              ',records_json FROM emails' + where +
                              " ORDER BY CASE state WHEN 'pending' THEN 0 WHEN 'blocked' THEN 1 "
                              "WHEN 'processing' THEN 2 ELSE 3 END,updated_at DESC,email LIMIT ? OFFSET ?",
                              [*args, limit, offset]).fetchall()
            links = sum(len(json.loads(r[0])) for r in db.execute('SELECT records_json FROM emails'))
        items = []
        for row in rows:
            item = dict(row)
            item['records'] = json.loads(item.pop('records_json'))
            items.append(item)
        return {'counts': counts, 'items': items, 'property_links': links, 'collect_error': self.collect_error,
                'filtered_total': total, 'offset': offset, 'limit': limit}

    def import_selected(self, emails):
        if (not isinstance(emails, list) or not 1 <= len(emails) <= 100
                or any(not isinstance(email, str) or not _EMAIL.fullmatch(email) for email in emails)):
            raise ValueError('请选择 1 至 100 个有效邮箱')
        emails = list(dict.fromkeys(email.strip().lower() for email in emails))
        settings = self.settings()
        if not settings['base_url'] or not settings['api_key']:
            raise ValueError('请先保存服务地址和 API Key')
        self.collect()
        with self.db() as db:
            existing = {r[0] for r in db.execute('SELECT email FROM emails')}
        if any(email not in existing for email in emails):
            raise ValueError('所选邮箱已变化，请刷新后重新选择')
        results = []
        for email in emails:
            self.process_one(email=email, manual=True)
            with self.db() as db:
                result = dict(db.execute('SELECT email,state,error FROM emails WHERE email=?', (email,)).fetchone())
            results.append(result)
        return {'items': results, 'imported': sum(r['state'] == 'submitted' for r in results)}

    def retry(self):
        with self.db() as db:
            return db.execute("UPDATE emails SET state='pending',next_at=0,error='' WHERE state='blocked'").rowcount

    @staticmethod
    def _check(response):
        if response.status_code not in (200, 201):
            # Never retain remote bodies, URLs or headers containing credentials.
            raise RemoteError(response.status_code)
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError('invalid response')
        if not isinstance(data.get('email_count'), int) or not isinstance(data.get('record_count'), int):
            raise ValueError('invalid import response')
        return data

    def process_one(self, email=None, manual=False):
        now = time.time()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            settings = json.loads(db.execute('SELECT value FROM settings WHERE id=1').fetchone()[0])
            if not settings['enabled'] and not manual:
                return False
            if manual:
                if not email:
                    raise ValueError('手动导入必须指定邮箱')
                row = db.execute("SELECT * FROM emails WHERE email=? AND (state IN ('pending','blocked') "
                                 "OR (state='processing' AND next_at<=?))", (email, now)).fetchone()
            else:
                row = db.execute("SELECT * FROM emails WHERE state IN ('pending','processing') AND next_at<=? "
                                 'ORDER BY created_at LIMIT 1', (now,)).fetchone()
            if not row:
                return False
            row = dict(row)
            payload = row['delivery_json'] if row['delivery_json'] != '[]' else row['records_json']
            if payload == '[]':
                db.execute("UPDATE emails SET state='blocked',error='没有对应的通过房源资料' WHERE email=?", (row['email'],))
                return True
            lease = uuid.uuid4().hex
            base = row['base_url'] or settings['base_url']
            db.execute("UPDATE emails SET state='processing',lease=?,next_at=?,attempts=attempts+1,"
                       'base_url=?,updated_at=?,delivery_json=? WHERE email=?',
                       (lease, now + 180, base, now, payload, row['email']))
        try:
            with httpx.Client(timeout=20, trust_env=False, follow_redirects=False, transport=self.transport) as client:
                headers = {'X-API-Key': settings['api_key']}
                if not row['registered']:
                    remote = load_remote_knowledge(client, base, headers)
                    plan = plan_knowledge_import(json.loads(payload), remote)
                    if plan['ambiguous']:
                        raise RemoteError(409)
                    if plan['records']:
                        body = {'mode': 'append', 'records': plan['records']}
                        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:24]
                        response = client.post(base + '/api/integrations/knowledge/import',
                            headers={**headers, 'Idempotency-Key': 'pool-register-v3-' + row['token'] + '-' + digest}, json=body)
                        self._check(response)
                    with self.db() as db:
                        db.execute('UPDATE emails SET registered=1 WHERE email=? AND lease=?', (row['email'], lease))
            with self.db() as db:
                db.execute("UPDATE emails SET state='submitted',error='',updated_at=? WHERE email=? AND lease=?",
                           (time.time(), row['email'], lease))
        except Exception as exc:
            code = exc.code if isinstance(exc, RemoteError) else None
            blocked = code is not None and 400 <= code < 500 and code not in (408, 429)
            message = f'远端 HTTP {code}' if code else '连接异常或响应格式异常，等待重试'
            delay = min(3600, 30 * 2 ** min(row['attempts'], 7))
            with self.db() as db:
                db.execute('UPDATE emails SET state=?,error=?,next_at=?,updated_at=? WHERE email=? AND lease=?',
                           ('blocked' if blocked else 'pending', message, time.time() + delay, time.time(), row['email'], lease))
        return True

    def _run(self):
        next_scan = 0
        while not self.stop_event.is_set():
            try:
                if time.monotonic() >= next_scan:
                    try:
                        self.collect()
                        self.collect_error = ''
                    except Exception:
                        self.collect_error = '读取采集记录暂时失败，将自动重试；已有邮箱继续推送'
                    next_scan = time.monotonic() + 15
                if self.process_one():
                    # Pace knowledge imports and avoid a tight request loop.
                    self.stop_event.wait(2.1)
                    continue
            except Exception:
                log.warning('邮箱池暂时不可用，将自动重试')
            self.stop_event.wait(2)

    def start(self):
        self.thread = threading.Thread(target=self._run, name='email-pool', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=25)


class RemoteError(Exception):
    def __init__(self, code):
        self.code = code


_pool = None


def start():
    global _pool
    try:
        _pool = Pool(config.DATA_DIR / 'email_pool.sqlite3', config.DB_PATH)
        _pool.start()
    except Exception:
        _pool = None
        log.warning('邮箱池启动失败，采集服务继续运行')


def stop():
    if _pool:
        _pool.stop()


def current():
    if _pool is None:
        raise HTTPException(503, '邮箱池尚未启动')
    return _pool


@router.get('/email-pool')
def page():
    return FileResponse(Path(__file__).resolve().parent.parent / 'static' / 'email-pool.html',
                        headers={'Cache-Control': 'no-store, max-age=0'})


@router.get('/api/email-pool/settings')
def settings_get():
    return current().settings(public=True)


@router.put('/api/email-pool/settings')
def settings_put(body: dict):
    try:
        return current().configure(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get('/api/email-pool')
def pool_status(state: str = '', offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)):
    try:
        return current().status(state=state, offset=offset, limit=limit)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post('/api/email-pool/import-selected')
def pool_import_selected(body: dict):
    try:
        return current().import_selected(body.get('emails'))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post('/api/email-pool/retry')
def pool_retry():
    return {'retried': current().retry()}
