"""离线验证步骤 3 疑似列表、标题手势和只读图片弹窗。"""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import tests
import run
from server import config, store


class TripleReviewTests(unittest.TestCase):
    def test_only_rejected_for_uncertain_street_evidence(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DB_PATH=root / "test.db", SHOTS_DIR=root))
        store.init_db()
        for index, (conclusion, step3) in enumerate([
            ("不通过", "suspect：AI 判定=suspect 树木遮挡"),
            ("待人工", "suspect：Mapillary 补证 · 经营核查 | AI 判定 = suspect 转角遮挡"),
            ("待重试", "suspect：DeepSeek 对比调用失败"),
            ("不通过", "suspect：街景未核实门牌"),
            ("通过", "pass：AI 判定=pass"),
            ("待人工", ""),
            ("通过", "suspect：AI 判定=suspect"),
            ("不通过", "suspect：DeepSeek 对比调用失败"),
            ("不通过", "suspect：AI 判定=suspect 门牌不符"),
            ("不通过", "suspect：同楼置信度过低"),
            ("不通过", "suspect：经营核查 缺少挂牌原图，不能确认同楼经营状态"),
            ("不通过", "fail：经营核查 目标楼首层有营业铺面 | AI 判定=pass (置信度 0.7)"),
            ("不通过", ""),
            ("不通过", ""),
            ("不通过", ""),
        ], 1):
            rid = store.insert_record(dict(address=f"{index} Sample St, Seattle, WA", conclusion=conclusion))
            notes = {9:"街景门牌与目标地址不一致", 11:"经营核查：缺少挂牌原图，不能确认同楼经营状态",
                     13:"街景证据不足，无法确认同楼：AI 判定=suspect",
                     14:"报价置信度不足", 15:"Smarty 地址置信度过低"}.get(index, "")
            store.update_record(rid, step3=step3, step4="AI 判定=suspect", notes=notes)
        before = store.list_records()
        with patch.object(store, "list_records", side_effect=AssertionError("all records")):
            response = TestClient(run.app).get("/api/records/street-suspects")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["id"] for row in response.json()], [13, 11, 10, 4, 1])
        self.assertTrue(all(r["conclusion"]=="不通过" for r in response.json()))
        self.assertEqual(TestClient(run.app).get("/api/records/street-suspects/rejected").json(), response.json())
        self.assertEqual(store.list_records(), before)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js")
    def test_gesture_preserves_selection_and_shows_all_photos_without_writes(self):
        html = (Path(__file__).resolve().parents[1] / "static/index.html").read_text(encoding="utf8")
        self.assertIn('id="recordsHeading">核查记录</h3>', html)
        js = html.split("<script>", 1)[1].split("</script>", 1)[0]
        feature = js[js.index("let suspectRequest"):js.index("/* ---------- 核查记录操作")]
        modal = js[js.index("function previousListingPhotos"):js.index('$("#reviewClose").onclick')]
        script = r"""
const assert = require('node:assert/strict'), window = globalThis, nodes = {};
let click, now = 0, reviewingRecord, reads = 0, calls = [];
const document = {addEventListener(k, f){click=f;}}, performance={now:()=>now};
const $ = id=>nodes[id]??={hidden:false,style:{},replaceChildren(){this.innerHTML=""}};
$("#streetSuspects").hidden = true;
$("#recFilter").value = "待重试";
const row={id:24,step3:"suspect：AI 判定=suspect",conclusion:"不通过",address:"Test"};
let legacy=false;
const loadOneRecord=async id=>{reads++;assert.equal(id,24);return {...row,
  screenshots:["original.jpg","_maps_review_1.png"],street_views:{"_maps_review_1.png":false}}};
const fetch=async (url,opts)=>{calls.push(url);assert.ok(!opts.method);
  if(legacy && url.endsWith("/rejected")) return {ok:false,status:404};
  return {ok:true,json:async()=>[{...row,review_reason:"ai"},{...row,id:25,step3:"suspect：DeepSeek 对比调用失败"},
    {...row,id:28,conclusion:"待重试",notes:"合格图片不足",review_reason:"shortage"},
    {...row,id:26,conclusion:"通过",review_reason:"ai"},{...row,id:27,step3:"suspect：街景未核实门牌",review_reason:"missing"}]}};
const esc=String,srcChip=()=>'',shotName=String,shotUrl=String,reviewLabel=String,panoramaLink=()=> '';
""" + feature + modal + r"""
const tap=()=>click({target:$("#recordsHeading")});
(async()=>{
  tap();tap();assert.equal(calls.length,0);
  now=2000;tap();assert.equal(calls.length,0);
  click({target:$("#other")});tap();tap();assert.equal(calls.length,0);
  tap();await new Promise(setImmediate);
  assert.deepEqual(calls,["/api/records/street-suspects/rejected"]);
  assert.doesNotMatch($("#suspectRows").innerHTML,/#26/);
  $("#suspectReason").value="shortage";$("#suspectReason").onchange();
  assert.match($("#suspectRows").innerHTML,/#28/);
  assert.doesNotMatch($("#suspectRows").innerHTML,/#24/);
  $("#suspectReason").value="ai";$("#suspectReason").onchange();
  assert.doesNotMatch($("#suspectRows").innerHTML,/#27/);
  assert.equal($("#streetSuspects").hidden,false);
  const button={dataset:{suspect:"0"}};
  await $("#suspectRows").onclick({target:{closest:()=>button}});
  assert.equal(reads,1);
  assert.match($("#reviewShots").innerHTML,/data-full="original.jpg"/);
  assert.match($("#reviewShots").innerHTML,/data-full="_maps_review_1.png"/);
  assert.doesNotMatch($("#reviewShots").innerHTML,/checkbox/);
  assert.equal($("#viewControls").hidden,true);
  $("#suspectBack").onclick();
  assert.equal($("#recordsCard").hidden,false);
  assert.equal($("#recFilter").value,"待重试");
  legacy=true;tap();tap();tap();await new Promise(setImmediate);
  assert.equal(calls.at(-1),"/api/records?conclusion="+encodeURIComponent("不通过"));
  assert.match($("#suspectRows").innerHTML,/#24/);
  assert.doesNotMatch($("#suspectRows").innerHTML,/#25|#26/);
  $("#suspectReason").value="missing";$("#suspectReason").onchange();
  assert.match($("#suspectRows").innerHTML,/#27/);
  assert.doesNotMatch($("#suspectRows").innerHTML,/#24/);
})().catch(error=>{console.error(error);process.exitCode=1});
"""
        subprocess.run(["node", "--check", "-"], input=js, text=True, encoding="utf8", check=True)
        subprocess.run(["node", "-"], input=script, text=True, encoding="utf8", check=True, timeout=10)
