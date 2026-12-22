"""Evidence expansion regressions. Every external request is mocked."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import tests
from server import config, email_enrich as mail, store, email_pool
from server.steps import broker_directory as directory, contact_discovery as discovery, serper_enrich as s


WHO = dict(name='Jane Doe', first='Jane', last='Doe', company='Acme Realty', domain='',
           city='Irvine', state='CA', phone='9495550123')
URL = 'https://acme-realty.example/people/jane-doe'
ORG = '<script type="application/ld+json">' + json.dumps({
    '@type': 'Organization', 'name': 'Acme Realty', 'url': 'https://acme-realty.example'}) + '</script>'
CARD = '<h1>Jane Doe</h1><p>Acme Realty</p><p>Irvine, CA</p><p>Direct: 949-555-0123</p><p>jane.doe@acme-realty.example</p>'


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=self.root, DB_PATH=self.root/'test.db',
                                        SERPER_API_KEY='offline', EMAIL_ENRICH_ENABLED=True))
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('offline only')))

    def test_new_company_requires_org_and_same_personal_phone(self):
        self.assertEqual(discovery.parse_discovered(ORG+CARD, URL, WHO)['status'], 'hit')
        self.assertEqual(discovery.parse_discovered(CARD, URL, WHO)['status'], 'unverified')
        self.assertEqual(discovery.parse_discovered(ORG+CARD, URL, dict(WHO, phone=''))['status'], 'unverified')
        self.assertEqual(discovery.parse_discovered(ORG+CARD, URL, dict(WHO, phone='9495550199'))['status'], 'conflict')

    def test_org_url_must_match_candidate_host(self):
        html = ORG.replace('https://acme-realty.example', 'https://other.example') + CARD
        self.assertEqual(discovery.parse_discovered(html, URL, WHO)['status'], 'unverified')

    def test_missing_location_with_official_phone_anchor_and_state_conflict(self):
        who = dict(WHO, company='CBRE', domain='cbre.com')
        html = CARD.replace('Acme Realty', 'CBRE').replace('acme-realty.example', 'cbre.com')
        url = 'https://cbre.com/people/jane-doe'
        self.assertEqual(s._parse_team_html(html.replace('<p>Irvine, CA</p>', ''), url, who)['status'], 'hit')
        self.assertNotEqual(s._parse_team_html(html.replace('<p>Irvine, CA</p>', ''), url, dict(who, phone=''))['status'], 'hit')
        self.assertEqual(s._parse_team_html(html.replace('Irvine, CA', 'Dallas, TX'), url, who)['status'], 'conflict')

    def test_middle_initial_requires_phone_and_first_only_email_requires_anchor(self):
        html = CARD.replace('Jane Doe', 'Jane A. Doe').replace('jane.doe@', 'jane@')
        self.assertEqual(discovery.parse_discovered(ORG+html, URL, WHO)['status'], 'hit')
        self.assertNotEqual(discovery.parse_discovered(ORG+html, URL, dict(WHO, phone=''))['status'], 'hit')
        self.assertFalse(discovery.middle_variant('Jane A Doe', 'Jane B Doe'))
        self.assertFalse(discovery.middle_variant('Jane Doe', 'Jane Doe Jr'))
        self.assertFalse(discovery.middle_variant('Jane Doe', 'Janet Doe'))

    def test_shared_phone_or_multiple_emails_still_conflict(self):
        for html in (CARD+'<footer>Office: 949-555-0123</footer>', CARD+'<p>other@acme-realty.example</p>'):
            self.assertEqual(discovery.parse_discovered(ORG+html, URL, WHO)['status'], 'conflict')

    def test_exact_labeled_license_can_anchor_official_page(self):
        who = dict(WHO, company='CBRE', domain='cbre.com', phone='', broker_license='01234567')
        html = '<h1>Jane A. Doe</h1><p>CBRE</p><p>CA DRE #01234567</p><p>jane.doe@cbre.com</p>'
        self.assertEqual(s._parse_team_html(html, 'https://cbre.com/people/jane-doe', who)['status'], 'hit')
        self.assertNotEqual(s._parse_team_html(html.replace('01234567','09999999'), 'https://cbre.com/people/jane-doe', who)['status'], 'hit')

    def test_display_credentials_do_not_become_part_of_person_name(self):
        result = mail.parse_agent('Drey Campbell PhD, CCIM, Principal（Lee & Associates - Boise）')
        self.assertEqual(result['name'], 'Drey Campbell')

    def test_public_url_blocks_internal_addresses_and_checks_dns(self):
        for url in ('http://public.example/a', 'https://127.0.0.1/a', 'https://example.local/a',
                    'https://user:pass@public.example/a', 'https://localhost/a'):
            self.assertFalse(discovery.public_url(url))
        with patch.object(discovery.socket, 'getaddrinfo', return_value=[(2,1,6,'',('10.0.0.1',443))]):
            self.assertFalse(discovery.public_url(URL, resolve=True))

    def test_raw_search_reused_across_batches_and_errors_not_cached(self):
        with patch.object(s, '_post_search', return_value=({'organic': []}, 200)) as post:
            s._batch_search('same query', directory.BrokerCache(), None)
            s._batch_search('same query', directory.BrokerCache(), None)
            self.assertEqual(post.call_count, 1)
        with patch.object(s, '_post_search', return_value=(None, 503)) as post:
            s._batch_search('failed query', directory.BrokerCache(), None)
            s._batch_search('failed query', directory.BrokerCache(), None)
            self.assertEqual(post.call_count, 2)

    def test_cached_discovered_page_revalidates_new_request(self):
        record = discovery.parse_discovered(ORG+CARD, URL, WHO)
        self.assertEqual(s._revalidate_cached(record, WHO)['status'], 'hit')
        self.assertEqual(s._revalidate_cached(record, dict(WHO, phone='9495550199'))['status'], 'conflict')

    def test_candidates_saved_only_in_trace_never_formal_email_or_pool(self):
        store.init_db()
        rid = store.insert_record(dict(address='100 Main St, Irvine CA 92614', agent='Jane Doe',
                                       conclusion='通过', email='', phone='9495550123'))
        row = store.get_record(rid)
        result = {'status': 'unverified', 'candidates': [{'email': 'jane@acme-realty.example',
                  'url': URL, 'reason': '官网归属待核验'}]}
        with patch.object(mail, 'resolve', return_value=result):
            mail.enrich_record(row)
        saved = store.get_record(rid, include_trace=True)
        self.assertEqual(saved['email'], '')
        self.assertEqual(saved['quality']['email_trace']['candidates'], result['candidates'])
        pool = email_pool.Pool(self.root/'pool.db', config.DB_PATH)
        self.assertEqual(pool.collect(), 0)


if __name__ == '__main__':
    unittest.main()
