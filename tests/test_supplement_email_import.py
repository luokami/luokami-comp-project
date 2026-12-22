"""Local mapping safeguards; no provider calls or live database access."""
import copy
import unittest

import tests
from scripts.import_supplement_emails import plan_import


class SupplementImportTests(unittest.TestCase):
    def setUp(self):
        self.record = {'id': 1, 'address': '100 Main St', 'listing_url': 'https://listing.example/one',
                       'agent': 'Jane Doe', 'conclusion': '通过', 'email': '', 'quality': '{}', 'email_trace': '{}'}
        self.item = {'sheet_row': 2, 'main': {'地址': '100 Main St', '网址': 'https://listing.example/one',
                     '中介姓名': 'Jane Doe', '邮箱': 'jane@firm.example'}, 'agent': 'Jane Doe',
                     'email': 'jane@firm.example', 'url': 'https://firm.example/jane-doe', 'note': ''}

    def state(self, item=None, records=None):
        return plan_import([item or self.item], records or [self.record])[0]['state']

    def test_consistent_mapping_accepts_first_name_only_mailbox(self):
        self.assertEqual(self.state(), 'ready')

    def test_different_existing_email_never_overwritten(self):
        self.record['email'] = 'other@firm.example'
        self.assertEqual(self.state(), 'skipped')
        self.record['email'] = self.item['email']
        self.assertEqual(self.state(), 'existing')

    def test_explicit_conflict_is_preserved(self):
        self.record['email_trace'] = '{"status":"conflict"}'
        self.assertEqual(self.state(), 'skipped')
        self.record['email_trace'] = '{}'
        self.record['quality'] = '{"broker_context":{"identity_conflict":true}}'
        self.assertEqual(self.state(), 'skipped')

    def test_ambiguous_mapping_name_mismatch_and_generic_mail_are_skipped(self):
        self.assertEqual(self.state(records=[self.record, copy.deepcopy(self.record)]), 'skipped')
        item = copy.deepcopy(self.item)
        item['agent'] = 'Janet Doe'
        self.assertEqual(self.state(item), 'skipped')
        item = copy.deepcopy(self.item)
        item['email'] = item['main']['邮箱'] = 'info@firm.example'
        self.assertEqual(self.state(item), 'skipped')

    def test_display_title_preserved_while_checking_person_format(self):
        self.record['agent'] = self.item['agent'] = self.item['main']['中介姓名'] = 'Jane Doe PhD, CCIM, Principal (Firm)'
        self.assertEqual(self.state(), 'ready')
        self.assertIn('PhD', self.record['agent'])

    def test_duplicate_targets_are_not_double_imported(self):
        result = plan_import([self.item, self.item], [self.record])
        self.assertEqual([r['state'] for r in result], ['ready', 'skipped'])


if __name__ == '__main__':
    unittest.main()
