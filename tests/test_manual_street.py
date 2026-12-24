import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from fastapi.testclient import TestClient
from PIL import Image
import tests
import run
from server import config, store, manual_street, photo_policy


class ManualStreetTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DATA_DIR=root, DB_PATH=root/"app.db", SHOTS_DIR=root))
        store.init_db()
        url = "https://www.loopnet.com/Listing/123/"
        address = "123 Main St, Austin, TX 78701"
        rid = store.insert_record(dict(address=address, source="loopnet", listing_url=url,
                                       conclusion="不通过", price=1200, area=800))
        msg = "Found 0 companies ≤ 5，查重通过"
        q = dict(address_status="楼栋已核验", listing=dict(source="loopnet", url=url),
                 terms=dict(office_status="office",use_type="Office",base_monthly=1200,area_sf=800),
                 retry_context=dict(budget=[0,2000]), verification=dict(address=address,listing_url=url,
                 street=None, duplicates=dict(status="pass",message=msg)))
        paths = [root/f"r{rid}_maps_review_34_-118_{i}_pano_123.png" for i in range(4)]
        for p in paths:
            Image.effect_noise((450,320),30).convert("RGB").save(p)
        store.update_record(rid, step1="pass：挂牌", step2="pass：地址", step3="suspect：AI 判定=suspect 树木遮挡",
                            step4="pass："+msg,notes="街景证据不足，无法确认同楼：AI 判定=suspect",
                            quality=q, price_check={}, screenshots=list(map(str,paths)))
        self.client = TestClient(run.app)
        self.url = f"/api/records/{rid}"
        self.rid = rid
        self.row = self.client.get(self.url).json()
        self.body = dict(confirmed=True, independent_office=True, no_storefront=True,
                         revision=self.row["street_review_revision"],views=[p.name for p in paths[:3]])

    def post(self, **changes):
        return self.client.post(self.url+"/approve-street",json={**self.body,**changes})

    def shortage(self):
        q = self.row["quality"]
        q["business"] = {"status": "pass"}
        q["verification"]["street"] = dict(status="pass", message="同楼已匹配")
        store.update_record(self.rid, conclusion="待重试", step3="pass：同楼已匹配", price_check={"pending": True},
                            notes="合格图片不足3张（现有2张），待补图后再通过", quality=q)
        self.body.update(revision=self.client.get(self.url).json()["street_review_revision"],
                         views=self.body["views"][:1])

    def test_shortage_one_view(self):
        self.shortage()
        rows = self.client.get("/api/records/street-suspects/rejected").json()
        self.assertEqual([r["review_reason"] for r in rows], ["shortage"])
        self.assertEqual(self.post(views=[]).status_code, 422)
        self.assertEqual(self.post().status_code, 200)
        new = store.get_record(self.rid)
        self.assertTrue(new["quality"]["manual_street"]["photo_shortage_confirmed"])
        self.assertTrue(manual_street.excel_export._manual_shortage_photo(new))
        self.assertFalse(manual_street.excel_export._manual_shortage_photo(new, set()))
        self.assertEqual(self.client.get("/api/records/street-suspects/rejected").json(), [])

    def test_shortage_other_conditions(self):
        self.shortage()
        store.update_record(self.rid, step4="fail：公司数超限")
        self.assertEqual(self.post(revision=self.client.get(self.url).json()["street_review_revision"]).status_code, 422)
        store.update_record(self.rid, notes="详情页访问受限，待重试")
        self.assertNotIn("street_review_revision", self.client.get(self.url).json())

    def test_shortage_reject(self):
        self.shortage()
        self.assertEqual(self.client.post(self.url+"/reject-street", json=self.body).status_code, 200)
        self.assertEqual(store.get_record(self.rid)["conclusion"], "不通过")

    def test_office_review_requires_explicit_confirmations(self):
        q = self.row["quality"]
        q["terms"]["office_status"] = "review"
        store.update_record(self.rid, quality=q)
        self.body.update(revision=self.client.get(self.url).json()["street_review_revision"])
        self.assertEqual(self.post(independent_office=False).status_code, 422)
        self.assertEqual(self.post(no_storefront="true").status_code, 422)
        self.assertEqual(self.post().status_code, 200)
        self.assertTrue(store.get_record(self.rid)["quality"]["manual_street"]["independent_office"])

    def test_uncertain_use_history(self):
        q = self.row["quality"]
        for label in ("", "Office/Retail", "Retail, Office", "Flex", "Shared Space"):
            q["terms"].update(office_status="review" if label else "unknown", use_type=label)
            store.update_record(self.rid, quality=q)
            entry, = self.client.get("/api/records/street-suspects/rejected").json()
            self.assertEqual((entry["review_reason"], entry["street_reason"]), ("use", "ai"))
            self.assertNotIn("quality", entry)
            detail = self.client.get(self.url).json()
            self.assertFalse(detail["street_review_blocker"])
            self.assertEqual(self.post(revision=detail["street_review_revision"], independent_office=False).status_code, 422)

    def test_incomplete_use_does_not_skip_checks(self):
        q = self.row["quality"]
        q["terms"].update(office_status="review", use_type="Flex")
        store.update_record(self.rid, quality=q, step1="warn：用途不明", step2="", step3="", step4="",
                            notes=manual_street.USE_INCOMPLETE)
        entry, = self.client.get("/api/records/street-suspects/rejected").json()
        self.assertEqual(entry["review_reason"], "use_pending")
        detail = self.client.get(self.url).json()
        self.assertTrue(detail["street_review_blocker"])
        self.assertEqual(self.post(revision=detail["street_review_revision"]).status_code, 422)
        q["terms"].update(office_status="exclude", use_type="Retail")
        store.update_record(self.rid, quality=q)
        self.assertEqual(self.client.get("/api/records/street-suspects/rejected").json(), [])

    def test_reject(self):
        store.update_record(self.rid, screenshots=[], step4="fail：公司数超限")
        old = store.get_record(self.rid)
        detail = self.client.get(self.url).json()
        self.assertTrue(detail["street_review_blocker"])
        self.assertTrue(detail["street_can_reject"])
        endpoint = self.url+"/reject-street"
        body = dict(confirmed=True, revision=detail["street_review_revision"])
        self.assertEqual(self.client.post(endpoint,json=self.body).status_code,409)
        self.assertEqual(self.client.post(endpoint,json=dict(body,confirmed=False)).status_code,400)
        self.assertEqual(self.client.post(endpoint,json=body).status_code,200)
        new = store.get_record(self.rid)
        self.assertEqual(new, dict(old,reviewed=1,price_check=new["price_check"]))
        self.assertTrue(store._quality_dict(new["price_check"])["street_rejected_at"])
        self.assertEqual(self.client.get("/api/records/street-suspects/rejected").json(),[])
        self.assertNotIn("street_review_revision", self.client.get(self.url).json())
        self.assertEqual(self.client.post(endpoint,json=body).status_code,409)
        self.assertEqual(self.post(revision=manual_street.revision(new)).status_code,409)

    def test_pass(self):
        self.assertEqual(self.row["street_review_blocker"], "")
        response = self.post()
        self.assertEqual(response.status_code,200,response.text)
        new = store.get_record(self.rid)
        self.assertEqual(new["conclusion"],"通过")
        self.assertTrue(new["reviewed"])
        self.assertEqual(new["quality"]["manual_street"]["previous_step3"],self.row["step3"])
        self.assertEqual(new["step4"],self.row["step4"])
        self.assertCountEqual([Path(p).name for p in photo_policy.approval_photos(new)], self.body["views"])
        self.assertEqual(self.post().status_code,409)

    def test_old_manual_approval_and_future_new_passes_sort_first_without_renumbering(self):
        existing = [store.insert_record(dict(address=f"{n} Other St, Austin, TX", conclusion="通过"))
                    for n in (456, 789)]
        previous = {rid: store.get_record(rid)["seq_pass"] for rid in existing}
        response = self.post(views=self.body["views"][:1])
        self.assertEqual(response.status_code, 200, response.text)
        rows = self.client.get("/api/records", params={"conclusion": "通过", "visible": 1}).json()
        self.assertEqual([r["id"] for r in rows], [self.rid, *reversed(existing)])
        self.assertEqual(rows[0]["seq"], max(previous.values()) + 1)
        self.assertEqual(self.client.get("/api/records", params={"conclusion": "通过", "visible": 1,
                                                              "offset": 1}).json()[0]["id"], existing[-1])
        new_id = store.insert_record(dict(address="999 New St, Austin, TX", conclusion="通过"))
        new_rows = self.client.get("/api/records", params={"conclusion": "通过"}).json()
        self.assertEqual([r["id"] for r in new_rows], [new_id, self.rid, *reversed(existing)])
        self.assertEqual([r["seq"] for r in new_rows], [4, 3, 2, 1])
        self.assertEqual({rid: store.get_record(rid)["seq_pass"] for rid in existing}, previous)

    def test_manual_one_or_two_views_without_extra_note(self):
        for count in (1, 2):
            with self.subTest(count=count):
                # prepare is read-only; check both selections before submitting once.
                quality, message = manual_street.prepare(
                    self.row, self.body["views"][:count], independent_office=True, no_storefront=True)
                self.assertTrue(quality["manual_street"]["photo_shortage_confirmed"])
                self.assertNotIn("note", quality["manual_street"])
                self.assertNotIn("我自己房源看过", message)
                self.assertEqual(quality["manual_street"]["previous_notes"], self.row["notes"])
        response = self.post(views=self.body["views"][:1])
        self.assertEqual(response.status_code, 200, response.text)
        new = store.get_record(self.rid)
        self.assertEqual(new["conclusion"], "通过")
        self.assertTrue(new["reviewed"])
        self.assertNotIn("我自己房源看过", new["notes"])
        self.assertEqual(len(photo_policy.approval_photos(new)), 1)
        self.assertTrue(manual_street.excel_export._manual_shortage_photo(new))
        self.assertFalse(manual_street.excel_export._needs_photo(new))
        self.assertEqual(photo_policy.MIN_APPROVAL_PHOTOS, 3)

    def test_manual_one_view_still_rejects_invalid_image_and_unconfirmed_checks(self):
        view = self.body["views"][:1]
        self.assertEqual(self.post(views=view, independent_office=False).status_code, 422)
        self.assertEqual(self.post(views=view, no_storefront=False).status_code, 422)
        (Path(config.SHOTS_DIR) / view[0]).write_bytes(b"not an image")
        self.assertEqual(self.post(views=view).status_code, 422)
        self.assertEqual(store.get_record(self.rid)["conclusion"], "不通过")

    def test_invalid_or_stale(self):
        for views in ([], ["../bad.png"], self.body["views"]*2):
            self.assertEqual(self.post(views=views).status_code,422)
        self.assertEqual(self.post(confirmed=False).status_code,400)
        store.update_record(self.rid,step4="fail：重复")
        self.assertEqual(self.post().status_code,409)
        self.assertEqual(store.get_record(self.rid)["conclusion"],"不通过")

    def test_failed_address(self):
        store.add_failed_address(self.row["address"], "查重", "公司数超限")
        self.assertEqual(self.post().status_code,409)
        self.assertEqual(store.get_record(self.rid)["conclusion"],"不通过")

    def test_edited_or_conflict(self):
        store.update_record(self.rid,notes="")
        self.assertTrue(manual_street.blocker(store.get_record(self.rid)))
        self.assertFalse(run._street_review_reason(dict(self.row,step3="AI 判定=suspect 街景门牌与目标地址不一致")))
        self.row["quality"]["verification"]["street"] = dict(detail=dict(source_numbers=["234"]))
        self.assertTrue(manual_street.blocker(self.row))

    def test_other_conditions(self):
        for key in ("step1","step2","step4"):
            self.assertTrue(manual_street.blocker(dict(self.row, **{key:"fail"})))
        for change in (dict(business=dict(status="fail",ground_storefront="present")),
                       dict(terms=dict(self.row["quality"]["terms"],office_status="unknown",use_type="Retail")),
                       dict(retry_context=dict(budget=[0,500]))):
            self.assertTrue(manual_street.blocker(dict(self.row, quality={**self.row["quality"],**change})))
