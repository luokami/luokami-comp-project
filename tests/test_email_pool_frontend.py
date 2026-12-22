"""Browser interaction check against mocked APIs only; no real knowledge writes."""
from pathlib import Path
import unittest
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright


class EmailPoolFrontendTests(unittest.TestCase):
    def test_pending_visibility_and_manual_import_controls(self):
        state, calls = {'value': 'pending'}, []
        record = {'emails': ['person@example.com'], 'address': '300 New St',
                  'agent_name': 'Test Person', 'price': '$1200', 'phone': '2125550123',
                  'property_url': 'https://listing.example/new'}

        def handler(route):
            request, url = route.request, urlsplit(route.request.url)
            if url.path == '/email-pool':
                return route.fulfill(content_type='text/html', body=(Path(__file__).resolve().parent.parent /
                    'static/email-pool.html').read_text(encoding='utf-8'))
            if url.path.endswith('/settings'):
                return route.fulfill(json={'base_url': 'https://mail.invalid', 'api_key_set': True,
                                           'enabled': False, 'mode': 'knowledge_only'})
            if url.path.endswith('/import-selected'):
                self.assertEqual(request.post_data_json, {'emails': ['person@example.com']})
                calls.append(request.post_data_json)
                state['value'] = 'submitted'
                return route.fulfill(json={'imported': 1, 'items': [
                    {'email': 'person@example.com', 'state': 'submitted', 'error': ''}]})
            if url.path == '/api/email-pool':
                filtered = parse_qs(url.query).get('state', [''])[0]
                row = {'email': 'person@example.com', 'state': state['value'], 'registered': 0,
                       'attempts': 0, 'error': '', 'records': [record]}
                items = [row] if filtered in ('', state['value']) else []
                return route.fulfill(json={'counts': {state['value']: 1}, 'items': items,
                    'property_links': 1, 'filtered_total': len(items), 'collect_error': ''})
            return route.fulfill(status=404)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=
                'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe', headless=True)
            try:
                page = browser.new_page()
                page.route('**/*', handler)
                page.goto('http://email-pool.test/email-pool')
                page.get_by_text('300 New St', exact=False).wait_for()
                self.assertEqual(page.locator('#filter').input_value(), 'pending')
                page.get_by_role('button', name='导入', exact=True).click()
                page.wait_for_function("document.getElementById('message').textContent.includes('已导入 1/1')")
                state['value'] = 'pending'
                page.locator('#refresh').click()
                page.get_by_role('checkbox', name='选择 person@example.com', exact=True).check()
                with page.expect_response('**/import-selected') as result:
                    page.get_by_role('button', name='导入所选（1）', exact=True).click()
                result.value.finished()
                page.wait_for_function("document.getElementById('message').textContent.includes('已导入 1/1')")
                self.assertEqual(len(calls), 2)
                self.assertFalse(page.locator('#enabled').is_checked())
            finally:
                browser.close()


if __name__ == '__main__':
    unittest.main()
