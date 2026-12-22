"""Offline integration checks; synthetic emails and a fake remote, no real sending."""
import json
import io
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import email_pool


class EmailPoolTests(unittest.TestCase):
    def test_service_change_cannot_carry_saved_key_to_new_destination(self):
        self.pool.configure({'base_url': 'https://mail.invalid', 'api_key': 'old-service-key'})
        for value in ({'base_url': 'https://other.invalid'},
                      {'base_url': 'https://other.invalid', 'api_key': ''}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.pool.configure(value)
            self.assertEqual(self.pool.settings()['base_url'], 'https://mail.invalid')
        result = self.pool.configure({'base_url': 'https://other.invalid', 'api_key': 'new-service-key'})
        self.assertEqual(result['base_url'], 'https://other.invalid')
        self.assertNotIn('api_key', result)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.source = self.base / 'source.db'
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("CREATE TABLE records(email TEXT, conclusion TEXT,address TEXT DEFAULT '100 Main St',"
                       "price TEXT DEFAULT '$1200/月',agent TEXT DEFAULT 'Test Person',phone TEXT DEFAULT '2125550123',"
                       "listing_url TEXT DEFAULT 'https://listing.example/one')")
            db.executemany('INSERT INTO records(email,conclusion) VALUES(?,?)', [
                (' Person@Example.com ', '通过'), ('person@example.com', '通过'),
                ('fail@example.com', '不通过'), ('missing', '通过'),
                ('a@example.com\nB@example.com', '通过'), ('.bad@example.com', '通过')])
        self.requests = []
        self.fail_import = False
        self.auth_error = False
        self.pool = email_pool.Pool(self.base / 'pool.db', self.source, httpx.MockTransport(self.remote))

    def remote(self, request):
        if request.method == 'GET':
            if self.auth_error:
                return httpx.Response(401)
            return httpx.Response(200, json={'records': []})
        self.requests.append(request)
        if self.auth_error:
            return httpx.Response(401, text='secret credential')
        self.assertTrue(request.url.path.endswith('/knowledge/import'))
        if self.fail_import:
            raise httpx.ReadTimeout('secret credential', request=request)
        return httpx.Response(200, json={'email_count': 1, 'record_count': 1})

    def enable(self):
        self.pool.configure({'enabled': True, 'base_url': 'https://mail.invalid',
                             'api_key': 'secret credential'})

    def due(self):
        with self.pool.db() as db:
            db.execute('UPDATE emails SET next_at=0')

    def test_only_passed_valid_emails_and_persistent_dedup(self):
        self.assertEqual(self.pool.collect(), 1)
        self.assertEqual(self.pool.collect(), 0)
        other = email_pool.Pool(self.base / 'pool.db', self.source)
        self.assertEqual(other.collect(), 0)
        self.assertEqual(other.status()['items'][0]['email'], 'person@example.com')

    def test_disabled_collects_without_network(self):
        self.pool.collect()
        self.assertFalse(self.pool.process_one())
        self.assertEqual(self.requests, [])

    def test_multiple_properties_retained_with_one_deduplicated_email(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO records(email,conclusion,address,listing_url) VALUES(?,?,?,?)",
                       ('person@example.com', '通过', '200 Other St', 'https://listing.example/two'))
        self.enable()
        self.assertEqual(self.pool.collect(), 1)
        self.assertEqual(self.pool.status()['property_links'], 2)
        self.pool.process_one()
        payload = json.loads(self.requests[0].content)
        self.assertEqual(len(payload['records']), 2)
        self.assertEqual({r['address'] for r in payload['records']}, {'100 Main St', '200 Other St'})
        self.assertEqual(len(self.requests), 1)  # knowledge import only

    def test_edits_update_unattempted_snapshot_but_preserve_inflight_retry(self):
        self.enable()
        self.pool.collect()
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE records SET price='$1500/月'")
        self.pool.collect()
        self.fail_import = True
        self.pool.process_one()
        registration = self.requests[0]
        self.assertEqual(json.loads(registration.content)['records'][0]['price'], '$1500/月')
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE records SET price='$1800/月'")
        self.pool.collect()
        with self.pool.db() as db:
            db.execute('UPDATE emails SET registered=0')
        self.due()
        self.pool.process_one()
        self.assertEqual(registration.content, self.requests[1].content)
        self.assertEqual(registration.headers['Idempotency-Key'], self.requests[1].headers['Idempotency-Key'])

    def test_manual_registration_survives_collect_until_source_changes(self):
        self.pool.collect()
        with self.pool.db() as db:
            db.execute('UPDATE emails SET registered=1,delivery_json=records_json')
        self.pool.collect()
        self.assertEqual(self.pool.status()['items'][0]['registered'], 1)
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE records SET phone='2125550199'")
        self.pool.collect()
        self.assertEqual(self.pool.status()['items'][0]['registered'], 0)

    def test_remote_dedup_skips_existing_association_despite_richer_metadata(self):
        local = {'emails': ['person@example.com'], 'address': '100 Main St',
                 'property_url': 'https://listing.example/one', 'agent_name': 'Test Person', 'price': '$1200'}
        remote = {**local, 'emails': 'person@example.com,other@example.com', 'area': '900', 'source_name': 'CBRE'}
        plan = email_pool.plan_knowledge_import([local], [remote])
        self.assertEqual(plan['records'], [])
        self.assertEqual(plan['skipped_associations'], 1)
        changed = dict(local, price='$1500')
        plan = email_pool.plan_knowledge_import([changed], [remote])
        self.assertEqual(plan['records'], [])
        self.assertEqual(plan['metadata_differences'], 1)

    def test_new_email_reuses_remote_property_fields_and_distinct_contacts_stay_separate(self):
        local = {'emails': ['person@example.com'], 'address': '100 Main St',
                 'property_url': 'https://listing.example/one', 'agent_name': 'Test Person', 'price': '$1200'}
        remote = {**local, 'emails': 'other@example.com', 'area': '900', 'source_name': 'CBRE', 'price': '$1000'}
        plan = email_pool.plan_knowledge_import([local], [remote])
        self.assertEqual(plan['records'][0]['area'], '900')
        self.assertEqual(plan['records'][0]['price'], '$1000')
        self.assertEqual(plan['records'][0]['emails'], ['person@example.com'])
        plan = email_pool.plan_knowledge_import([dict(local, agent_name='Other Person')], [remote])
        self.assertEqual(plan['records'][0]['agent_name'], 'Other Person')
        self.assertEqual(plan['records'][0]['price'], '$1200')

    def test_ambiguous_remote_property_is_not_arbitrarily_selected(self):
        local = {'emails': ['person@example.com'], 'address': '100 Main St',
                 'property_url': 'https://listing.example/one', 'agent_name': 'Test Person'}
        remote = [{**local, 'emails': 'one@example.com'}, {**local, 'emails': 'two@example.com', 'price': '$1500'}]
        plan = email_pool.plan_knowledge_import([local], remote)
        self.assertEqual(plan['records'], [])
        self.assertEqual(len(plan['ambiguous']), 1)

    def test_manual_sync_is_knowledge_only_and_second_sync_does_not_post(self):
        from scripts import sync_pool_knowledge as sync
        pool = email_pool.Pool(self.base / 'email_pool.sqlite3', self.source)
        pool.configure({'enabled': False, 'base_url': 'https://mail.invalid', 'api_key': 'fake'})
        remote, calls = [], []
        def handler(request):
            calls.append((request.method, request.url.path))
            if request.method == 'GET':
                return httpx.Response(200, json={'records': remote})
            self.assertTrue(request.url.path.endswith('/knowledge/import'))
            remote.extend(json.loads(request.content)['records'])
            return httpx.Response(200, json={'record_count': 1, 'email_count': 1})
        with patch.multiple(sync.config, DATA_DIR=self.base, DB_PATH=self.source), redirect_stdout(io.StringIO()):
            for directory in ('sync1', 'sync2'):
                client = httpx.Client(transport=httpx.MockTransport(handler))
                with patch.object(sync.httpx, 'Client', return_value=client):
                    sync.run(self.base / directory, apply=True)
        self.assertEqual(sum(method == 'POST' for method, _ in calls), 1)
        self.assertFalse(pool.settings()['enabled'])
        self.assertEqual(pool.status()['items'][0]['attempts'], 0)
        self.assertEqual(pool.status()['items'][0]['registered'], 1)

    def test_removed_unattempted_record_never_registers_empty_property(self):
        self.enable()
        self.pool.collect()
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute('DELETE FROM records')
        self.pool.collect()
        self.pool.process_one()
        self.assertEqual(self.pool.status()['items'][0]['state'], 'blocked')
        self.assertEqual(self.requests, [])

    def test_new_property_after_import_is_queued_without_any_sending(self):
        self.enable()
        self.pool.collect()
        self.pool.process_one()
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO records(email,conclusion,address,listing_url) VALUES(?,?,?,?)",
                       ('person@example.com', '通过', '300 New St', 'https://listing.example/new'))
        self.pool.collect()
        self.assertEqual(self.pool.status()['items'][0]['state'], 'pending')
        self.pool.process_one()
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(all(r.url.path.endswith('/knowledge/import') for r in self.requests))

    def test_legacy_sender_setting_removed_and_manual_import_marked_complete(self):
        self.pool.collect()
        with self.pool.db() as db:
            settings = self.pool.settings()
            settings['account_id'] = 2
            db.execute('UPDATE settings SET value=?', (json.dumps(settings),))
            db.execute('UPDATE emails SET registered=1,delivery_json=records_json')
        migrated = email_pool.Pool(self.base / 'pool.db', self.source)
        self.assertNotIn('account_id', migrated.settings())
        self.assertFalse(migrated.settings()['enabled'])
        self.assertEqual(migrated.status()['items'][0]['state'], 'submitted')

    def test_status_prioritizes_pending_and_paginates_without_losing_counts(self):
        with self.pool.db() as db:
            for i in range(125):
                db.execute("INSERT INTO emails(email,token,state,created_at,updated_at) VALUES(?,?,'submitted',0,100)",
                           (f'old{i}@example.com', f'old{i}'))
        self.pool.collect()
        first = self.pool.status(limit=50)
        self.assertEqual(first['items'][0]['email'], 'person@example.com')
        self.assertEqual(first['filtered_total'], 126)
        pending = self.pool.status(state='pending')
        self.assertEqual(len(pending['items']), 1)
        self.assertEqual(pending['counts']['submitted'], 125)
        last = self.pool.status(state='submitted', offset=100, limit=50)
        self.assertEqual(len(last['items']), 25)

    def test_manual_import_only_selected_email_while_auto_disabled(self):
        self.pool.configure({'base_url': 'https://mail.invalid', 'api_key': 'fake'})
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO records(email,conclusion) VALUES('other@example.com','通过')")
        self.pool.collect()
        result = self.pool.import_selected(['person@example.com'])
        self.assertEqual(result['imported'], 1)
        self.assertFalse(self.pool.settings()['enabled'])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(json.loads(self.requests[0].content)['records'][0]['emails'], ['person@example.com'])
        self.assertEqual(self.pool.status(state='pending')['items'][0]['email'], 'other@example.com')

    def test_manual_import_validates_selection_before_network(self):
        self.pool.configure({'base_url': 'https://mail.invalid', 'api_key': 'fake'})
        self.pool.collect()
        for selection in ([], None, 'person@example.com', ['unknown@example.com'], ['bad']):
            with self.subTest(selection=selection), self.assertRaises(ValueError):
                self.pool.import_selected(selection)
        self.assertEqual(self.requests, [])

    def test_manual_import_respects_existing_lease_and_recovers_blocked_row(self):
        self.pool.configure({'base_url': 'https://mail.invalid', 'api_key': 'fake'})
        self.pool.collect()
        with self.pool.db() as db:
            db.execute("UPDATE emails SET state='processing',next_at=?", (time.time()+180,))
        self.assertEqual(self.pool.import_selected(['person@example.com'])['items'][0]['state'], 'processing')
        self.assertEqual(self.requests, [])
        with self.pool.db() as db:
            db.execute("UPDATE emails SET state='blocked'")
        self.assertEqual(self.pool.import_selected(['person@example.com'])['imported'], 1)

    def test_manual_import_api_and_filter_validation(self):
        self.pool.configure({'base_url': 'https://mail.invalid', 'api_key': 'fake'})
        app = FastAPI()
        app.include_router(email_pool.router)
        with patch.object(email_pool, '_pool', self.pool), TestClient(app) as client:
            self.assertEqual(client.get('/api/email-pool?state=invalid').status_code, 400)
            self.assertEqual(client.get('/api/email-pool?offset=-1').status_code, 422)
            self.assertEqual(client.post('/api/email-pool/import-selected', json={'emails': []}).status_code, 400)
            response = client.post('/api/email-pool/import-selected', json={'emails': ['person@example.com']})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['imported'], 1)
            self.assertFalse(self.pool.settings()['enabled'])

    def test_register_properties_only_and_never_create_send_job(self):
        self.enable()
        self.pool.collect()
        self.assertTrue(self.pool.process_one())
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(json.loads(self.requests[0].content),
                         {'mode': 'append', 'records': [{'emails': ['person@example.com'], 'code': '',
                          'sequence_no': '', 'area': '', 'source_name': '',
                          'address': '100 Main St', 'price': '$1200/月', 'agent_name': 'Test Person',
                          'phone': '2125550123', 'property_url': 'https://listing.example/one'}]})
        self.assertEqual(self.pool.status()['items'][0]['state'], 'submitted')
        self.assertNotIn('job_ids', self.pool.status()['items'][0])
        self.assertFalse(self.pool.process_one())
        self.pool.collect()
        self.assertFalse(self.pool.process_one())

    def test_import_timeout_resumes_with_same_key_after_restart(self):
        self.enable()
        self.pool.collect()
        self.fail_import = True
        self.pool.process_one()
        first = self.requests[-1]
        self.assertEqual(self.pool.status()['items'][0]['registered'], 0)
        self.assertNotIn('secret', self.pool.status()['items'][0]['error'])
        self.pool = email_pool.Pool(self.base / 'pool.db', self.source, httpx.MockTransport(self.remote))
        self.due()
        self.fail_import = False
        self.pool.process_one()
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(first.headers['Idempotency-Key'], self.requests[-1].headers['Idempotency-Key'])
        self.assertEqual(first.content, self.requests[-1].content)

    def test_auth_failure_blocks_and_manual_retry_recovers(self):
        self.enable()
        self.pool.collect()
        self.auth_error = True
        self.pool.process_one()
        self.assertEqual(self.pool.status()['items'][0]['state'], 'blocked')
        self.assertEqual(self.pool.status()['items'][0]['error'], '远端 HTTP 401')
        self.assertFalse(self.pool.process_one())
        self.auth_error = False
        self.assertEqual(self.pool.retry(), 1)
        self.pool.process_one()
        self.assertEqual(self.pool.status()['items'][0]['state'], 'submitted')

    def test_claim_is_exclusive_and_expired_claim_recovers(self):
        self.enable()
        self.pool.collect()
        with self.pool.db() as db:
            db.execute("UPDATE emails SET state='processing',next_at=?", (time.time() + 180,))
        self.assertFalse(self.pool.process_one())
        self.due()
        self.pool.process_one()
        self.assertEqual(self.pool.status()['items'][0]['state'], 'submitted')

    def test_config_validation_masking_and_destination_guard(self):
        for data in ({'enabled': True}, {'base_url': 'https://u:p@mail.invalid'},
                     {'base_url': 'https://mail.invalid?key=secret'}, {'api_key': 'invalid\nkey'}):
            with self.assertRaises(ValueError):
                self.pool.configure(data)
        self.enable()
        self.assertNotIn('api_key', self.pool.settings(public=True))
        self.assertTrue(self.pool.settings(public=True)['api_key_set'])
        self.pool.configure({'enabled': False})
        self.assertEqual(self.pool.settings()['api_key'], 'secret credential')
        self.enable()
        self.pool.collect()
        self.fail_import = True
        self.pool.process_one()
        with self.assertRaises(ValueError):
            self.pool.configure({'base_url': 'https://other.invalid'})
        self.pool.configure({'api_key': 'replacement'})

    def test_rate_limit_and_invalid_success_response_are_not_submitted(self):
        self.enable()
        self.pool.collect()
        for response in (httpx.Response(429), httpx.Response(202, json={'job_ids': []})):
            self.pool.transport = httpx.MockTransport(lambda req: response)
            self.due()
            self.pool.process_one()
            self.assertEqual(self.pool.status()['items'][0]['state'], 'pending')

    def test_second_worker_cannot_claim_inflight_email(self):
        self.enable()
        self.pool.collect()
        other = email_pool.Pool(self.base / 'pool.db', self.source, httpx.MockTransport(self.remote))
        def remote(request):
            self.assertFalse(other.process_one())
            return self.remote(request)
        self.pool.transport = httpx.MockTransport(remote)
        self.pool.process_one()
        self.assertEqual(len(self.requests), 1)

    def test_service_lifespan_hooks_and_home_link(self):
        import run
        with patch.object(email_pool, 'start') as start, patch.object(email_pool, 'stop') as stop:
            with TestClient(run.app) as client:
                start.assert_called_once()
                self.assertIn('/email-pool', client.get('/').text)
                self.assertEqual(client.get('/email-pool').status_code, 200)
            stop.assert_called_once()

    def test_routes_save_without_echoing_credentials(self):
        app = FastAPI()
        app.include_router(email_pool.router)
        with patch.object(email_pool, '_pool', self.pool), TestClient(app) as client:
            response = client.put('/api/email-pool/settings', json={
                'enabled': True, 'base_url': 'https://mail.invalid', 'api_key': 'secret credential'})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('secret credential', response.text)
            self.assertNotIn('secret credential', client.get('/api/email-pool/settings').text)
            self.assertEqual(client.get('/email-pool').status_code, 200)
            self.assertIn('no-store', client.get('/email-pool').headers['cache-control'])
            self.assertEqual(client.get('/api/email-pool').status_code, 200)
            self.assertNotIn('account_id', response.json())
            self.assertEqual(response.json()['mode'], 'knowledge_only')


if __name__ == '__main__':
    unittest.main()
