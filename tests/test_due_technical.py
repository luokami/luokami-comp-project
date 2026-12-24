"""仅用临时库验证技术重试资格、领取和历史保护。"""
from datetime import datetime
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import tests
from server import config, recovery, store


class TechnicalRetryTests(unittest.TestCase):
    budget = (0, 5000)

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root / "app.db",
                                         SHOTS_DIR=root / "shots"))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("offline")))
        store.init_db()

    def create(self, number=101, age=3600, *, late=False, notes=None, check=None):
        url = f"https://www.loopnet.com/Listing/example/{number}/"
        quality = dict(listing=dict(source="loopnet", url=url))
        if late:
            quality.update(terms=dict(base_monthly=1400, area_sf=800, office_status="office"),
                           address_status="楼栋已核验", unit="")
        rid = store.insert_record(dict(source="loopnet", listing_url=url, quality=quality,
                                       address=f"{number} Main St, Los Angeles, CA 90012"),
                                  budget=self.budget)
        fields = (dict(step1="pass：1400", step2="pass：Smarty 双绿",
                       step3="suspect：地图页面加载超时", step4="pass：Found 1 companies")
                  if late else dict(step1="warn：LoopNet 详情页正文或地址未就绪，待重试"))
        store.update_record(rid, conclusion="待重试", price_check=check or {},
                            notes=notes or ("步骤3技术问题，本轮跳过：地图页面加载超时"
                                            if late else "详情页正文或地址未就绪，待重试"), **fields)
        db = store._con()
        try:
            stamp = datetime.fromtimestamp(time.time() - age).isoformat(timespec="seconds")
            db.execute("UPDATE records SET created_at=? WHERE id=?", (stamp, rid))
            db.commit()
        finally:
            db.close()
        return store.get_record(rid)

    def due(self, **changes):
        params = dict(city="Los Angeles", state="CA", budget=self.budget, sources=["loopnet"])
        return list(recovery.technical_due(**{**params, **changes}))

    def test_scope_and_cap(self):
        self.create(101, 10)
        self.create(102, 8 * 86400)
        first = self.create(103, 7200)
        self.create(104)
        for kw in (dict(city="Glendale"), dict(state="TX"), dict(sources=["crexi"]),
                   dict(budget=(1, 5000)), dict(limit=0)):
            self.assertEqual(self.due(**kw), [])
        self.assertEqual(len(self.due()), 2)
        ticket, = self.due(limit=1)
        self.assertEqual(ticket.row, first)
        self.assertIsNone(ticket.resume)
        self.assertFalse(ticket.explicit)
        self.assertEqual(ticket.mode, "technical")

    def test_never_retry_ambiguous_or_protected(self):
        row = self.create()
        for note in ("详情页 HTTP 403，待重试", "详情页 HTTP 429，待重试", "详情页链接或地址未核实，待重试",
                     "Smarty 额度耗尽，未完成验证", "超时", "街景证据不足", "工人处理异常"):
            self.assertFalse(recovery.technical_eligible(dict(row, notes=note), self.budget))
        for fields in (dict(reviewed=1), dict(conclusion="通过"), dict(price_check='{"manual":true}'),
                       dict(price_check='{"smarty_hold":true}'), dict(price_check='{"smarty_resume":{"after":0}}'),
                       dict(listing_url=row["listing_url"] + "x"), dict(quality={}),
                       dict(price_check='{"budget":[0,8000]}'), dict(price_check='{"smarty_resume":{}}'),
                       dict(step2="warn：未确定是否送达"), dict(price_check="invalid")):
            self.assertFalse(recovery.technical_eligible(dict(row, **fields), self.budget))
        store.add_failed_address(row["address"], "Smarty", "地址无效")
        self.assertEqual(self.due(), [])

    def test_loopnet_details_and_ordinary_listing_guard(self):
        row = self.create()
        self.assertTrue(recovery.technical_eligible(dict(row, notes="详情补抓超过时间预算，待重试"), self.budget))
        for reason in ("正文未加载", "地址解析失败", "关键字段未稳定"):
            updated = dict(row, notes=f"详情页正文或地址未就绪（{reason}），待重试")
            self.assertTrue(recovery.technical_eligible(updated, self.budget))
            self.assertTrue(recovery.technical_managed(updated))
        for note in ("详情页访问受限或需要验证，待重试", "详情页 HTTP 403，待重试",
                     "详情页正文或地址未就绪（地址冲突），待重试"):
            self.assertFalse(recovery.technical_eligible(dict(row, notes=note), self.budget))
            self.assertTrue(recovery.technical_managed(dict(row, notes=note)))
        self.assertTrue(store.has_record_for_address(row["address"], row["listing_url"],
                                                    budget=self.budget, increment=row))
        self.assertEqual(len(self.due()), 1)

    def test_atomic_history_and_cooldown(self):
        row = self.create()
        ticket, = self.due()
        ids = set()
        self.assertFalse(store.claim_recovery(row, ids, self.budget, mode=ticket.mode, explicit=True))
        self.assertTrue(store.claim_recovery(row, ids, self.budget, mode=ticket.mode))
        self.assertEqual(ids, {row["id"]})
        self.assertFalse(store.claim_recovery(row, set(), self.budget, mode=ticket.mode))
        current = store.get_record(row["id"])
        self.assertEqual(current["price_history"][-1]["notes"], row["notes"])
        self.assertEqual(current["conclusion"], "核查中")
        with store.automatic_record_updates(ticket):
            store.update_record(row["id"], conclusion="待重试", quality=dict(listing=row["quality"]["listing"]),
                                notes=row["notes"], price_check={})
        now = time.time()
        with patch("time.time", return_value=now + 3600):
            self.assertFalse(self.due())
            self.assertTrue(store.has_record_for_address(row["address"], row["listing_url"], budget=self.budget))
        with patch("time.time", return_value=now + 86410):
            self.assertEqual(len(self.due()), 1)
        with patch("time.time", return_value=now + 7 * 86400 - 1800):
            self.assertFalse(self.due())

    def test_verified_smart_address_reuses_checkpoint(self):
        row = self.create(late=True)
        self.assertTrue(recovery.technical_eligible(dict(row, step1="pass：Suite 403"), self.budget))
        ticket, = self.due()
        self.assertTrue(ticket.resume["skip_smarty"])
        self.assertIsNone(ticket.resume["reuse_r3"])
        self.assertFalse(recovery.technical_eligible(dict(row, step2=""), self.budget))
        self.assertFalse(recovery.technical_eligible(dict(row, quality={**row["quality"], "terms": {}}),
                                                     self.budget))
        for note in ("步骤3技术问题，本轮跳过：请求超时，HTTP 403", "查重本轮未完成：限流后超时"):
            self.assertFalse(recovery.technical_eligible(dict(row, notes=note), self.budget))
        store.update_record(row["id"], reviewed=1)
        self.assertFalse(store.claim_recovery(row, set(), self.budget, mode=ticket.mode, resume=ticket.resume))
