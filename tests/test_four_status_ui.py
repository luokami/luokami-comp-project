"""Execute the actual records and retry handlers against offline responses."""
from pathlib import Path
import re
import shutil
import subprocess
import unittest


HTML = (Path(__file__).resolve().parents[1] / "static/index.html").read_text(encoding="utf8")
SCRIPT = HTML.split("<script>", 1)[1].split("</script>", 1)[0]


def section(start, end):
    return SCRIPT[SCRIPT.index(start):SCRIPT.index(end, SCRIPT.index(start))]


FEATURE = (section("function isRetry(", "async function refreshRecBadge(")
           + section("function followNewTask(", '$("#stopBtn").onclick')
           + section("let retryPlan =", "window.deleteRecord ="))


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class FourStatusTests(unittest.TestCase):
    def run_js(self, test):
        script = r"""
        const assert = require('node:assert/strict');
        const window = globalThis, nodes = {}, calls = [], alerts = [], streams = [];
        let running = false, es = null, stat, startedAt, tabClicks = 0, timers = 0;
        const $ = id => nodes[id] ??= {
          style:{}, value:'', valueAsNumber:NaN, textContent:'', innerHTML:'',
          querySelectorAll(){return [];}, open:false,
          showModal(){this.open=true;}, close(){this.open=false; this.onclose?.();},
          click(){tabClicks++;}, scrollIntoView(){},
        };
        const alert = msg => alerts.push(msg);
        const resetEvidence = () => {}, setLogOpen = () => {}, resetWorkerPanel = () => {};
        const renderSources = () => {}, renderProgress = () => {}, startTimers = () => timers++;
        const listen = id => {streams.push(id); es={_taskId:id};};
        const row = {id:909, seq:3, created_at:'now', address:'123 Test St', conclusion:'待重试'};
        const mailRows = new Map([['909',row]]);
        let plan = {eligible:true, label:'续查Smarty及后续步骤', expected_created_at:'now',
                    address:row.address, expected_revision:'rev', requires_budget:false,budget:[0,3500]};
        let status=200, result={task_id:'new-task'};
        async function fetch(url, options={}) {
          calls.push({url, ...options});
          const reply=options.method==='POST'?result:plan;
          return {ok:status===200,status,json:async()=>reply};
        }
        """ + FEATURE + r"""
        const open = () => openRetry(row.id,{});
        const submit = () => $("#retryForm").onsubmit({preventDefault(){}});
        (async () => {
        """ + test + """
        })().catch(e=>{console.error(e);process.exitCode=1});
        """
        subprocess.run(["node", "-"], input=script, text=True, encoding="utf8", check=True, timeout=10)

    def test_four_filters_and_historical_conclusions(self):
        select = HTML.split('id="recFilter"', 1)[1].split("</select>", 1)[0]
        self.assertEqual(re.findall(r'<option value="([^"]*)"', select),
                         ["通过", "", "不通过", "待重试", "核查中"])
        for item in ('data-page="review"', "manual_review", "decideReview", "reviewPass",
                     "reviewReject", "reviewKeep", "reviewQueue"):
            self.assertNotIn(item, HTML)
        self.assertIn('onclick="openRecordPhotos(', HTML)
        self.assertIn('onclick="openRetry(', HTML)
        self.assertIn('$("#photoToggle").hidden = false;', SCRIPT)
        self.run_js(r"""
        renderRecStats({total:20,通过:2,不通过:4,待重试:5,核查中:2,待核查:4,待人工:3},20,20);
        const stats = $("#recStats").innerHTML;
        assert.match(stats,/重试 <b>5<\/b>/);
        assert.match(stats,/7 条历史旧状态/);
        assert.doesNotMatch(stats,/待核查|待人工/);
        assert.equal(conclusionLabel("待核查"),"历史 · 待核查");
        assert.equal(conclusionLabel("待人工"),"历史 · 待人工");
        assert.equal(conclusionLabel("待重试"),"重试");
        assert.equal(isRetry("通过"),false);
        assert.equal(isRetry("重试"),true);
        """)

    def test_saved_budget_and_single_submission_attach_returned_task(self):
        self.run_js(r"""
        await Promise.all([open(),open()]);
        assert.equal(calls.length,1);
        assert.equal($("#retryDialog").open,true);
        assert.match($("#retrySaved").textContent,/3500/);
        assert.equal($("#retryMin").disabled,true);
        assert.equal($("#retryMax").disabled,true);
        await Promise.all([submit(),submit()]);
        assert.equal(calls.length,2);
        assert.ok(calls.every(r=>r.url==='/api/records/909/retry'));
        assert.deepEqual(JSON.parse(calls[1].body),{expected_created_at:'now',expected_revision:'rev'});
        assert.deepEqual(streams,['new-task']);
        assert.equal(timers,1);
        assert.equal(tabClicks,1);
        assert.equal($("#retryDialog").open,false);
        """)

    def test_historical_budget_is_required_and_never_inferred(self):
        self.run_js(r"""
        plan={...plan,requires_budget:true,budget:null};
        await open();
        assert.equal($("#retryBudget").hidden,false);
        await submit();
        $("#retryMin").valueAsNumber=1800;
        $("#retryMax").valueAsNumber=1000;
        await submit();
        assert.equal(calls.length,1);
        assert.match($("#retryError").textContent,/有效预算/);
        $("#retryMin").valueAsNumber=0;
        await submit();
        assert.deepEqual(JSON.parse(calls[1].body),{expected_created_at:'now',
          expected_revision:'rev',price_min:0,price_max:1000});
        """)

    def test_changed_record_ineligible_record_and_busy_task_do_not_launch(self):
        self.run_js(r"""
        plan.address="Changed";
        await open();
        assert.match(alerts.pop(),/记录已变化/);
        plan.address=row.address;
        plan.eligible=false;
        plan.reason="不能重复计费";
        await open();
        assert.equal(alerts.pop(),plan.reason);
        plan.eligible=true;
        await open();
        $("#retryCancel").onclick();
        await submit();
        assert.equal(calls.length,3);
        await open();
        status=409;
        result={detail:"核查任务正在运行"};
        await submit();
        assert.equal($("#retryDialog").open,true);
        assert.equal($("#retryError").textContent,result.detail);
        assert.equal($("#retrySubmit").disabled,false);
        assert.deepEqual(streams,[]);
        assert.equal(tabClicks,0);
        assert.ok(calls.every(r=>r.url==='/api/records/909/retry'));
        """)

    def test_older_service_and_ambiguous_post_are_not_replayed(self):
        self.run_js(r"""
        status=404;
        plan.detail="Not Found";
        await open();
        assert.match(alerts.pop(),/尚未加载单条重试/);
        assert.equal($("#retryDialog").open,false);
        status=200;
        await open();
        status=503;
        await submit();
        await submit();
        assert.equal(calls.filter(r=>r.method==='POST').length,1);
        assert.match(alerts.pop(),/避免重复提交/);
        assert.deepEqual(streams,[]);
        """)
