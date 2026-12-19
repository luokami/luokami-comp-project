"""运行中人工判定、暂停补跑及浏览器提交行为。只使用临时数据库。"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import tests
import run
from server import config, store


class ManualReviewTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(config, "DB_PATH", Path(temp) / "app.db"))
        self.enterContext(patch.object(run, "task_running", return_value=True))
        self.enterContext(patch.object(run, "recheck_status", return_value={"running": False}))
        store.init_db()
        self.addr = "123 Main St, Birmingham, AL 35203"
        self.rid = store.insert_record(dict(address=self.addr, source="crexi", listing_url="https://example.org/1"))
        self.row = store.get_record(self.rid)

    def decision(self, label, **changes):
        body = dict(manual_review=True, expected_created_at=self.row["created_at"],
                    expected_listing_url=self.row["listing_url"], expected_address=self.addr,
                    conclusion=label, reviewed=0)
        return run.api_record_update(self.rid, {**body, **changes})

    def test_all_user_choices_survive_background_writes(self):
        for label in ("通过", "不通过", "待人工"):
            with self.subTest(label=label):
                self.assertTrue(self.decision(label)["task_running"])
                with store.automatic_record_updates(), self.assertRaises(store.ManualReviewPreserved):
                    store.update_record(self.rid, notes="机器结果", conclusion="核查中")
                row = store.get_record(self.rid)
                self.assertEqual((row["reviewed"], row["conclusion"]), (1, label))
                self.assertEqual(store.is_known_address(self.addr), label == "通过")

    def test_busy_task_still_blocks_recheck_and_id_renumbering(self):
        with patch.object(run.proxy_runtime, "check_once") as probe:
            for fn in (run.api_record_recheck34, run.api_record_delete):
                with self.assertRaises(run.HTTPException) as e:
                    fn(self.rid)
                self.assertEqual(e.exception.status_code, 409)
            probe.assert_not_called()
        self.assertEqual(store.get_record(self.rid), self.row)

    def test_stale_identity_cannot_be_approved(self):
        with self.assertRaises(run.HTTPException) as e:
            self.decision("通过", expected_listing_url="https://example.org/changed")
        self.assertEqual(e.exception.status_code, 409)
        self.assertFalse(store.is_known_address(self.addr))

    def test_manual_rejection_after_auto_pass_preserves_independent_import(self):
        store.finalize_automatic_pass(self.rid, self.addr)
        self.decision("不通过")
        self.assertFalse(store.is_known_address(self.addr))
        store.import_known_addresses([self.addr])
        store.finalize_automatic_pass(self.rid, self.addr)
        self.decision("待人工")
        self.assertTrue(store.is_known_address(self.addr))

    def test_legacy_recheck_respects_manual_policy_and_budget(self):
        data = dict(source="crexi", conclusion="不通过", step4="pass", notes="经营核查：首层办公布局、入口或经营状态未核实")
        for quality, reviewed, check, expected in (
                ({}, 0, {}, True),
                ({"admission_policy": "simple-office-v1"}, 0, {}, False),
                ({"terms": {"known_monthly": 6001}}, 0, {}, False),
                ({}, 1, {}, False), ({}, 0, {"manual": True}, False)):
            store.update_record(self.rid, **data, reviewed=reviewed, price_check=check, quality=quality)
            entries = store.city_listing_addresses("Birmingham", (0, 6000))
            self.assertEqual(entries[0][2], expected)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js")
    def test_browser_saves_first_without_recheck_prompt(self):
        page = (Path(__file__).resolve().parents[1] / "static" / "index.html").read_text("utf8")
        start = page.index("async function decideReview(")
        end = page.index("async function startRecheck34(", start)
        code = page[start:end] + """
        const assert = require('node:assert/strict');
        let reviewingRecord = {id: 42, created_at: 'now', listing_url: 'link', address: '123 Main St'};
        let calls = 0, prompts = 0, messages = [];
        const $ = () => ({click: () => {}});
        const confirm = () => {prompts++;return true};
        const alert = text => messages.push(text);
        const saveStreetViews = async () => true;
        const loadRecords = () => {}, loadReviewQueue = () => {};
        const fetch = async (url, options) => {
          calls++;
          assert.equal(url,'/api/records/42');
          assert.equal(options.method,'PUT');
          assert.equal(JSON.parse(options.body).manual_review,true);
          return {ok:true, json: async () => ({ok:true,task_running:true})};
        };
        decideReview('通过').then(() => {
          assert.equal(calls, 1);
          assert.equal(prompts, 1);
          assert.match(messages[0], /已保存/);
        }).catch(e => {console.error(e);process.exitCode=1;});
        """
        subprocess.run(["node", "-"], input=code, text=True, encoding="utf-8", check=True, timeout=10)
