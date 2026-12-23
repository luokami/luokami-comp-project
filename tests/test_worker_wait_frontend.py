"""工人面板离线回放。只读取本地 HTML，所有状态均为模拟数据。"""
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class WorkerWaitFrontendTests(unittest.TestCase):
    def test_idle_busy_stop_and_legacy_status(self):
        html = (Path(__file__).resolve().parents[1] / "static/index.html").read_text(encoding="utf8")
        for name in ("pgWaitBox", "pgWaitSummary"):
            self.assertEqual(html.count('id="' + name + '"'), 1)
        script = html[html.index("function showTaskStatus("):html.index('$("#startBtn").onclick')]
        js = """
        const assert = require("node:assert/strict"), nodes = {}, wkEls = {}, stat = {};
        const $ = key => nodes[key] ??= {};
        const ensureWorker = id => wkEls[id] ??= {pass:{},ago:{},dot:{},state:{},addr:{}};
        const renderSources=()=>{}, renderCollectionHealth=()=>{}, renderBreaker=()=>{}, proxyState="ready";
        let overall="", startedAt=0;
        const renderProgress = state => overall=state;
        """ + script + """
        const text = '<img src=x onerror="alert(1)"> 等待同站请求';
        const st = {workers_n:2,task_running:true,
          dispatch:{busy:[1],queued:9,searching:[],dispatched:20,wait_summary:text},
          workers:{1:{addr:"12 Main St",waiting_reason:"不应显示"},2:{waiting_reason:text}}};
        showTaskStatus(st);
        assert.equal(overall,"核查中");
        assert.equal($("#pgWaitBox").hidden,false);
        assert.equal($("#pgWaitSummary").textContent,text);
        assert.equal($("#pgWaitSummary").innerHTML,undefined);
        assert.equal(wkEls[1].state.textContent,"核查中");
        assert.equal(wkEls[1].addr.textContent,"12 Main St");
        assert.equal(wkEls[2].addr.textContent,text);
        assert.equal(wkEls[2].addr.innerHTML,undefined);
        st.dispatch.busy=[1,2];
        showTaskStatus(st);
        assert.equal($("#pgWaitBox").hidden,true);
        assert.equal(wkEls[2].addr.className,"wk-addr");
        assert.equal(wkEls[2].addr.textContent,"正在读取候选");
        st.dispatch.busy=[];
        delete st.workers[2].waiting_reason;
        delete st.dispatch.wait_summary;
        showTaskStatus(st);
        assert.equal(wkEls[2].addr.textContent,"等待领取候选");
        st.dispatch.wait_summary="等待冷却";
        st.workers[2].waiting_reason="等待冷却";
        showTaskStatus({...st,task_running:false});
        assert.equal($("#pgWaitBox").hidden,true);
        assert.equal(wkEls[2].addr.textContent,"—");
        showTaskStatus({...st,stopped:true});
        assert.equal($("#pgWaitBox").hidden,true);
        assert.equal(wkEls[2].state.textContent,"收尾中");
        assert.equal(wkEls[2].addr.textContent,"—");
        """
        subprocess.run(["node", "-"], input=js, text=True, encoding="utf8", check=True, timeout=10)
