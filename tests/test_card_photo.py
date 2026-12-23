"""合成截图和 DOM，验证来源主图归属，不访问网络或业务库。"""
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import tests
from PIL import Image
from server import browser, card_capture, card_photo, config
from server.feed_sites import DOMAINS
from server.steps import streetview


URL = "https://www.cbre.com/properties/properties-for-lease/office/details/US-123/main"
SRC = "https://mediaassets.cbre.com/fileassets/US-123/main.jpg"
ADDR = "101 Main St, Austin, TX 78701"


class CardPhotoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(config, "SHOTS_DIR", self.root))
        self.enterContext(patch.object(streetview, "_HASH_DB", self.root / "hashes.json"))
        self.enterContext(patch.object(browser, "stop_requested", return_value=False))
        self.path = str(self.root / "screen.png")
        screen = Image.new("RGB", (900, 650), "white")
        screen.paste("black", (30, 40, 220, 240))
        screen.save(self.path)
        self.item = dict(url=URL, text=ADDR, rect=[25, 35, 440, 400],
                         photo=dict(src=SRC, rect=[30, 40, 430, 240]))
        self.layout = dict(w=900, h=650, cards=[self.item])
        self.candidate = dict(listing_url=URL, address=ADDR)
        self.result = dict(status="pass", screenshot=self.path, candidates=[self.candidate])

    def capture(self):
        page = Mock()
        page.locator.return_value.evaluate.return_value = self.layout
        shot = Mock(return_value=self.path)
        with card_capture.enabled() as session:
            card_capture.shot(shot, page, "test")
            session.attach(self.result)
        shot.assert_called_once()
        return self.candidate.get("_listing_card_photo")

    def test_crop_only_and_save_once(self):
        card = self.capture()
        self.assertEqual(set(card), {"url", "address", "image"})
        with Image.open(BytesIO(card["image"])) as im:
            self.assertEqual(im.size, (400, 200))
        p = card_photo.save(self.candidate, "101 Main Street Ste 200, Austin, TX 78701", 3)
        self.assertTrue(Path(p).name.startswith("r3_photo_rendered"))
        self.assertEqual(Path(p).read_bytes(), card["image"])
        self.assertIsNone(card_photo.save(self.candidate, ADDR, 3))

    def test_registered_details_only(self):
        paths = dict(cbre="/properties/details/US-123/main", crexi="/lease/properties/123/main",
                     cityfeet="/cont/listing/main/cs123", loopnet="/Listing/main/123/",
                     commercialcafe="/commercial-property/tx/main", commercialsearch="/commercial-property/tx/main",
                     officespace="/tx/austin/123-main", cimls="/lease-listing/123/office-main",
                     nai="/properties/main-lease/")
        for source, domain in DOMAINS.items():
            with self.subTest(source=source):
                self.item["url"] = self.candidate["listing_url"] = "https://www." + domain + paths[source]
                self.candidate.pop("_listing_card_photo", None)
                self.assertIsNotNone(self.capture())

    def test_cbre_rejects_another_id_and_duplicates(self):
        self.item["photo"]["src"] = SRC.replace("US-123", "US-1234")
        self.assertIsNone(self.capture())
        self.assertIn("_screen_card",self.candidate)
        self.item["photo"]["src"] = SRC
        self.layout["cards"].append(dict(self.item,url=URL+"2",photo=dict(src=SRC+"?width=1200")))
        self.assertIsNone(self.capture())

    def test_conflicts_and_missing_pixels(self):
        card = self.capture()
        for updates in (dict(source="crexi"),dict(listing_url=URL+"2"),dict(shared_gallery=True),dict(is_campus=True)):
            self.assertIsNone(card_photo.save(dict(self.candidate,**updates), ADDR, 3))
        self.assertIsNone(card_photo.save(dict(self.candidate),ADDR.replace("101","201"),3))
        card["address"] = ADDR.replace("St,", "St Suite 3,")
        self.assertIsNone(card_photo.save(dict(self.candidate),ADDR.replace("St,", "St Suite 9,"),3))
        card.update(address=ADDR,image=b"not a photo")
        self.assertIsNone(card_photo.save(self.candidate,ADDR,3))
        for rect in ([0,0,400,200], [30,40,240,150]):
            self.item["photo"]["rect"] = rect
            self.assertIsNone(self.capture())

    @unittest.skipUnless(shutil.which("node"), "需要 Node")
    def test_dom_image_loading_cover_and_switch(self):
        script = """
        const assert = require("node:assert/strict");
        const location = new URL("https://www.cbre.com/search");
        const innerWidth=900, innerHeight=650, a=new URL("/properties/details/US-123/main",location);
        const img={src:"https://mediaassets.cbre.com/fileassets/US-123/main.jpg",complete:true,
          naturalWidth:800,naturalHeight:400,closest:()=>a,getBoundingClientRect:()=>({
            left:30,top:40,right:430,bottom:240,width:400,height:200})};
        const body={querySelectorAll:()=>[a]};
        Object.assign(a,{innerText:"101 Main St, Austin, TX 78701",parentElement:body,
          querySelector:s=>s==="img"?img:null, querySelectorAll:s=>s==="img"?[img]:[],
          closest:()=>null, matches:()=>false, contains:e=>e===img||e===a,
          getBoundingClientRect:()=>({left:25,top:35,right:440,bottom:400,width:415,height:365})});
        const getComputedStyle=()=>({visibility:"visible",display:"block",opacity:"1",filter:"none"});
        const document={elementFromPoint:()=>img};
        const layout="""+card_capture._LAYOUT+""";
        assert.deepEqual(layout(body).cards[0].photo.rect,[30,40,430,240]);
        img.complete=false;
        assert.equal(layout(body).cards[0].photo, undefined);
        img.complete=true;
        document.elementFromPoint=()=>a;
        assert.equal(layout(body).cards[0].photo, undefined);
        """
        subprocess.run(["node","-e",script],check=True,timeout=5)
