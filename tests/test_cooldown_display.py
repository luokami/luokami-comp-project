"""只用内存队列和模拟状态回放跨城等待、挂起、领取与倒计时。"""
from pathlib import Path
import shutil
import subprocess
import threading
import unittest
from unittest.mock import Mock, patch

from server.source_queue import SourceQueue
from server.source_recovery import Cooling


class CooldownDisplayTests(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("server.source_queue.time.monotonic", return_value=100.1))
        self.policy = Mock()
        self.policy.peek.return_value = None
        self.policy.read_busy.return_value = False
        self.q = SourceQueue(self.policy, "loopnet", track=True)
        self.card = dict(source="loopnet", listing_url="private/1")

    def test_cooling_is_source_scoped_and_ends_at_deadline(self):
        self.assertFalse(self.q.only_cooling())
        self.q.defer(self.card, read_after=110.4)
        self.q.put(dict(self.card, listing_url="private/2"))
        self.assertTrue(self.q.only_cooling())
        self.assertEqual(self.q.cooldown_status(), [
            dict(source="loopnet", label="LoopNet", count=2, seconds=11)])
        self.assertEqual(self.q.wait_summary(), "冷却 LoopNet 2条")
        self.q.put(dict(self.card, source="cbre"))
        self.assertFalse(self.q.only_cooling())
        self.assertEqual(self.q.get(False)["source"], "cbre")
        self.assertFalse(self.q.only_cooling())  # 其他来源仍在处理
        self.clock.return_value = 110.4
        self.assertEqual(self.q.cooldown_status(), [])
        self.assertIs(self.q.get(False), self.card)

    def test_local_work_and_pending_merge_are_not_cooldowns(self):
        self.q.defer(self.card, read_after=400)
        gate = threading.Event()
        self.q.put(dict(self.card, detail_loaded=True, _round_ready=gate))
        self.assertFalse(self.q.only_cooling())
        self.assertEqual(self.q.cooldown_status()[0]["count"], 1)
        gate.set()
        self.assertFalse(self.q.only_cooling())
        claims = self.q.claims(lambda: False, threading.Event())
        self.assertTrue(next(claims)["detail_loaded"])
        self.assertFalse(self.q.only_cooling())
        claims.close()
        self.assertTrue(self.q.only_cooling())

    def test_resume_uses_longer_delay_and_does_not_guess_unknown_deadline(self):
        self.q.defer(self.card, read_after=110)
        self.policy.peek.return_value = Cooling("loopnet", 120, "private", 1)
        self.assertEqual(self.q.cooldown_status()[0]["seconds"], 20)
        self.policy.peek.return_value = Cooling("loopnet", 105, "private", 1)
        self.assertEqual(self.q.cooldown_status()[0]["seconds"], 10)
        self.policy.peek.return_value = True
        self.assertIsNone(self.q.cooldown_status()[0]["seconds"])
        self.policy.peek.return_value = None
        self.policy.read_busy.return_value = True
        self.assertFalse(self.q.only_cooling())

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js")
    def test_six_workers_idle_then_one_processing(self):
        html = (Path(__file__).resolve().parents[1] / "static/index.html").read_text(encoding="utf8")
        script = html[html.index("function showTaskStatus("):html.index('$("#startBtn").onclick')]
        js = """
        const assert = require("node:assert/strict"), nodes = {}, wkEls = {}, stat = {};
        const $ = key => nodes[key] ??= {};
        const ensureWorker = id => wkEls[id] ??= {pass:{},ago:{},dot:{},state:{},addr:{}};
        const renderSources=()=>{}, renderCollectionHealth=()=>{}, renderBreaker=()=>{}, proxyState="ready";
        let overall="", now=0;
        const renderProgress = state => overall=state, performance={now:()=>now};
        """ + script + """
        const st = {workers_n:6, task_running:true,
          dispatch:{busy:[], queued:3, searching:[], dispatched:5, wait_summary:"冷却 LoopNet 3条",
            cooldowns:[{source:"loopnet",label:"LoopNet",count:3,seconds:296}]}};
        showTaskStatus(st);
        assert.equal(overall,"等待候选");
        assert.equal($("#pgWaitBox").hidden,true);
        assert.equal($("#pgCooldownBox").hidden,false);
        assert.match($("#pgCooldownSummary").textContent,/LoopNet 3 条.*296 秒/);
        assert.equal(Object.values(wkEls).filter(w=>w.state.textContent==="空闲").length,6);
        now+=1000; renderCooldowns();
        assert.match($("#pgCooldownSummary").textContent,/295 秒/);
        now+=296000; renderCooldowns();
        assert.match($("#pgCooldownSummary").textContent,/等待确认/);
        st.dispatch.busy = [1];
        st.dispatch.cooldowns[0].seconds = null;
        showTaskStatus(st);
        assert.equal(wkEls[1].state.textContent,"核查中");
        assert.match($("#pgDispatchStats").textContent,/空闲 5 人/);
        assert.match($("#pgCooldownSummary").textContent,/恢复时间待定/);
        showTaskStatus({...st, stopped:true});
        assert.equal($("#pgCooldownBox").hidden,true);
        """
        subprocess.run(["node", "-"], input=js, text=True, encoding="utf8", check=True, timeout=10)
