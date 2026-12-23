"""Run the page's selection, retry and progress handlers with offline HTTP responses."""
from pathlib import Path
import shutil
import subprocess
import unittest


HTML = (Path(__file__).resolve().parents[1] / "static/index.html").read_text(encoding="utf8")
SCRIPT = HTML.split("<script>", 1)[1].split("</script>", 1)[0]


def section(start, end):
    return SCRIPT[SCRIPT.index(start):SCRIPT.index(end, SCRIPT.index(start))]


FEATURE = (section("let recIdPicked =", "function pickedCountForAction(")
           + section('$("#pickByIdBtn").onclick', '$("#recSearch").onclick')
           + section("function isRetry(", "function isHistorical(")
           + section("let retryPlan =", "window.deleteRecord =")
           + section("function renderProgress(", "function renderBreaker(")
           + section("function renderCollectionHealth(", '$("#startBtn").onclick')
           + section("function followNewTask(", '$("#stopBtn").onclick')
           + section("async function restoreRunningTask(", "\nrestoreRunningTask();"))


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class BatchRetryFrontendTests(unittest.TestCase):
    def run_js(self, test):
        js = r"""
        const assert = require("node:assert/strict"), window = globalThis;
        const calls = [], alerts = [], logs = [], streams = [], nodes = {};
        const $ = id => nodes[id] ??= {
          style:{}, open:false, value:"", valueAsNumber:NaN, textContent:"",
          showModal(){this.open=true}, close(){this.open=false; this.onclose?.()},
          click(){}, scrollIntoView(){}
        };
        const visible = [{value:"101", checked:false}];
        const document = {getElementById:id=>$("#"+id),
          querySelectorAll:q=>q===".recPick" ? visible : visible.filter(c=>c.checked)};
        const alert = msg=>alerts.push(msg), appendLog = msg=>logs.push(msg);
        const resetEvidence=()=>{}, setLogOpen=()=>{}, renderSources=()=>{}, startTimers=()=>{};
        const renderBreaker=()=>{}, fmtDur=()=>"00:00", proxyState="ready", wkEls={};
        let running=false, es=null, startedAt=0, stat={}, workers;
        const resetWorkerPanel=n=>workers=n, listen=id=>streams.push(id);
        const ensureWorker=id=>wkEls[id] ??= {pass:{},ago:{},dot:{},state:{},addr:{}};
        const rows = Array.from({length:10}, (_,i)=>({id:101+i,seq:i+1,created_at:"day"+i,
          address:"address"+i,conclusion:"待重试"}));
        const mailRows = new Map(rows.map(r=>[String(r.id),r]));
        const plan = rows.map((r,i)=>({id:r.id,address:r.address,expected_created_at:r.created_at,
          expected_revision:"rev"+i,eligible:true,requires_budget:false,budget:[0,1000+i],label:"续查"}));
        let status=200, result={};
        async function fetch(url, options={}) {
          calls.push([url,options.body && JSON.parse(options.body)]);
          if(url==="/api/retries/plan") return {ok:true,status:200,json:async()=>({items:plan})};
          if(status===0) throw Error("timeout");
          return {ok:status===200,status,json:async()=>result};
        }
        """ + FEATURE + r"""
        recordIds = new Map(rows.map(r=>[r.seq,r.id]));
        const open=()=>$("#retryPickedBtn").onclick();
        const submit=()=>$("#batchForm").onsubmit({preventDefault(){}});
        (async()=>{
        """ + test + """
        })().catch(e=>{console.error(e);process.exitCode=1});
        """
        subprocess.run(["node", "-"], input=js, text=True, encoding="utf8", check=True, timeout=10)

    def test_hidden_ids_versions_missing_budget_and_single_launch(self):
        self.run_js(r"""
        $("#recIdRange").value="1-10,2";
        $("#pickByIdBtn").onclick();
        Object.assign(plan[1],{requires_budget:true,budget:null});
        plan[8].address="changed";
        Object.assign(plan[9],{eligible:false,reason:"仍在冷却"});
        await Promise.all([open(),open(),openRetry(101,{})]);
        assert.deepEqual(calls,[["/api/retries/plan",{ids:rows.map(r=>r.id)}]]);
        assert.match($("#batchSummary").textContent,/选中 10 条.*可重试 8 条.*跳过 2 条/);
        assert.match($("#batchItems").textContent,/仍在冷却/);
        assert.match($("#batchItems").textContent,/记录已变化/);
        assert.equal($("#batchMin").disabled,false);
        $("#batchMin").valueAsNumber=3000;
        $("#batchMax").valueAsNumber=2500;
        await submit();
        assert.equal(calls.length,1);
        assert.match($("#batchError").textContent,/有效预算/);
        $("#batchMin").valueAsNumber=0;
        result={task_id:"batch",target:7,workers:6,skipped:[{id:108,reason:"版本变化"}]};
        const pending=submit();
        assert.equal($("#batchCancel").disabled,true);
        await Promise.all([pending,submit()]);
        assert.equal(calls.length,2);
        const expected=rows.slice(0,8).map((r,i)=>({id:r.id,expected_created_at:r.created_at,
          expected_revision:"rev"+i}));
        Object.assign(expected[1],{price_min:0,price_max:2500});
        assert.deepEqual(calls[1],["/api/retries",{items:expected}]);
        assert.deepEqual(streams,["batch"]);
        assert.match(logs.join(""),/版本变化/);
        assert.equal(workers,6);
        assert.equal($("#pgPass").textContent,"0 / 7");
        assert.equal($("#pgBar").hidden,true);
        """)

    def test_visible_selection_conflict_all_skipped_and_ambiguous_submission(self):
        self.run_js(r"""
        await open();
        assert.equal(calls.length,0);
        visible[0].checked=true;
        await open();
        assert.deepEqual(calls[0][1],{ids:[101]});
        assert.equal($("#batchMin").disabled,true);
        status=409; result={detail:"已有任务运行"};
        await submit();
        assert.equal($("#batchError").textContent,result.detail);
        result={detail:"全部跳过",skipped:[{id:101,reason:"记录变化"}]};
        await submit();
        assert.match($("#batchItems").textContent,/记录变化/);
        assert.equal($("#batchSubmit").disabled,true);
        await submit();
        assert.equal(calls.length,3);
        $("#batchCancel").onclick();
        for(status of [503,0]) {
          const previous=calls.length;
          await open(); await submit(); await submit();
          assert.equal(calls.length,previous+2);
          assert.equal($("#batchDialog").open,false);
          assert.match(alerts.pop(),/避免重复提交/);
        }
        assert.deepEqual(streams,[]);
        """)

    def test_change_during_preview_and_no_eligible_rows_cannot_launch(self):
        self.run_js(r"""
        visible[0].checked=true;
        const preview=open();
        visible[0].checked=false;
        await preview;
        assert.match(alerts.pop(),/勾选或列表已变化/);
        assert.equal($("#batchDialog").open,false);
        visible[0].checked=true;
        plan[0].expected_created_at="new";
        await open();
        assert.equal($("#batchDetails").open,true);
        assert.equal($("#batchSubmit").disabled,true);
        assert.match($("#batchItems").textContent,/记录已变化/);
        await submit();
        assert.ok(calls.every(([url])=>url==="/api/retries/plan"));
        assert.deepEqual(streams,[]);
        """)

    def test_restore_progress_does_not_use_pass_target_or_first_rent(self):
        self.run_js(r"""
        result={task_running:true,task_id:"restored",target:9,workers_n:6,price_max:4500,
          processed:6,approved:1,retry_batch:true,dispatch:{busy:[1,2],queued:3,dispatched:6}};
        await restoreRunningTask();
        assert.deepEqual(streams,["restored"]);
        assert.doesNotMatch($("#taskMeta").textContent,/4500|目标/);
        assert.match($("#taskMeta").textContent,/批量重试.*9 条/);
        assert.equal($("#pgPass").textContent,"1 / 9");
        assert.match($("#pgFoot").textContent,/已开始 6 条/);
        assert.match($("#pgDispatchStats").textContent,/排队 3 条/);
        assert.equal($("#pgEtaBox").hidden,true);
        followNewTask("ordinary","普通任务",2,3);
        assert.equal($("#pgBar").hidden,false);
        assert.equal($("#pgEtaBox").hidden,false);
        assert.match($("#pgFoot").textContent,/目标 3 条通过/);
        """)
