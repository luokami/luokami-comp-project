"""Outages allow independent verification; conflicting identities still stop."""
import unittest
from unittest.mock import patch

import tests
from server import config, email_enrich as mail
from server.steps import broker_directory as directory, serper_enrich as serper


ROW = dict(agent='Jane Doe (CBRE)', address='100 Main St, Irvine, CA 92614',
           phone='9495550123', email='', conclusion='通过')
WHO = dict(name='Jane Doe', first='Jane', last='Doe', company='', domain='',
           city='Irvine', state='CA', phone='9495550123')
ITEM = dict(title='Jane Doe | CBRE', link='https://www.cbre.com/people/jane-doe',
            snippet='CBRE. Irvine, CA. Direct: 949-555-0123. jane.doe@cbre.com')


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.multiple(config, EMAIL_ENRICH_ENABLED=True, SERPER_API_KEY='offline',
                                        APOLLO_API_KEY='offline', HUNTER_API_KEY='offline'))
        self.member = self.enterContext(patch.object(mail, 'association_contact', return_value={'status': 'unavailable'}))
        self.public = self.enterContext(patch.object(directory, 'lookup_broker', return_value={}))
        self.search = self.enterContext(patch.object(serper, 'lookup', return_value={
            'status': 'hit', 'email': 'jane.doe@cbre.com', 'score': 95, 'source': 'Serper'}))
        self.paid = self.enterContext(patch.object(mail, '_paid'))

    def test_outage_continues_to_serper_without_provider_fallback(self):
        self.assertEqual(mail.resolve(ROW)['status'], 'hit')
        self.search.assert_called_once()
        self.paid.assert_not_called()

    def test_company_read_exception_continues(self):
        self.public.side_effect = OSError('connection unavailable')
        self.assertEqual(mail.resolve(ROW)['status'], 'hit')
        self.search.assert_called_once()

    def test_directory_conflict_never_searches(self):
        self.member.return_value = {'status': 'conflict'}
        self.assertEqual(mail.resolve(ROW)['status'], 'conflict')
        self.search.assert_not_called()
        self.paid.assert_not_called()

    def test_prior_identity_conflict_never_searches(self):
        row = dict(ROW, quality={'broker_context': {'agent': ROW['agent'], 'identity_conflict': True}})
        self.assertEqual(mail.resolve(row)['status'], 'no_identity')
        self.search.assert_not_called()

    def test_missing_company_reaches_discovery_but_not_paid_matching(self):
        row = dict(ROW, agent='Jane Doe')
        self.assertEqual(mail.resolve(row)['status'], 'hit')
        self.assertEqual(self.search.call_args.args[0]['company'], '')
        self.paid.assert_not_called()

    def test_explicit_branch_state_normalized_but_conflicting_state_stops(self):
        key = mail._context(dict(ROW, agent='Jane Doe (Colliers - Irvine, California)'))
        self.assertEqual(key[0]['company'], 'Colliers')
        self.assertIsNone(mail._context(dict(ROW, agent='Jane Doe (Colliers - Boise, Idaho)')))

    def test_branch_normalization_rejects_other_employers_before_state_label(self):
        self.assertEqual(mail._company_key('CBRE - JLL / Other Realty, California', 'Irvine', 'CA'), '')
        self.assertEqual(mail._company_key('CBRE - California', 'Irvine', 'CA'), 'CBRE')

    def test_discovered_employer_requires_existing_personal_phone_or_license(self):
        item = dict(ITEM, snippet='CBRE. Irvine, CA. jane.doe@cbre.com')
        for phone in ('', '9495550123'):
            with self.subTest(phone=phone), \
                    patch.object(serper, '_batch_search', return_value=({'organic': [item]}, 200)), \
                    patch.object(serper, '_fetch_team_page', return_value={'status': 'miss'}):
                self.assertNotEqual(serper._discover_employer(dict(WHO, phone=phone), lambda: False)['status'], 'hit')

    def test_no_paid_queries_in_free_only_mode(self):
        self.assertEqual(mail.resolve(ROW, allow_paid=False)['status'], 'directory_unavailable')
        self.search.assert_not_called()
        self.paid.assert_not_called()

    def test_discovery_uses_existing_card_validation(self):
        with patch.object(serper, '_batch_search', return_value=({'organic': [ITEM]}, 200)):
            result = serper._discover_employer(WHO, lambda: False)
        self.assertEqual(result['status'], 'hit')
        self.assertEqual(result['email'], 'jane.doe@cbre.com')

    def test_discovery_keeps_phone_conflicts(self):
        bad = dict(ITEM, snippet=ITEM['snippet'].replace('949-555-0123', '949-555-0199'))
        with patch.object(serper, '_batch_search', return_value=({'organic': [bad]}, 200)):
            self.assertEqual(serper._discover_employer(WHO, lambda: False)['status'], 'conflict')

    def test_discovery_rejects_third_party_and_multiple_employers(self):
        for items, status in (([dict(ITEM, link='https://directory.example/jane-doe')], 'unverified'),
                              ([ITEM, dict(ITEM, title='Jane Doe | JLL', link='https://www.jll.com/en-us/people/jane-doe')], 'conflict')):
            with self.subTest(status=status), patch.object(serper, '_batch_search', return_value=({'organic': items}, 200)):
                self.assertEqual(serper._discover_employer(WHO, lambda: False)['status'], status)

    def test_unknown_branch_or_conflicting_company_is_not_discovery(self):
        row = dict(ROW, company='JLL')
        self.assertEqual(mail.resolve(row)['status'], 'no_identity')
        self.search.assert_not_called()


if __name__ == '__main__':
    unittest.main()
