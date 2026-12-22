"""离线运行地址取证脚本，模拟后台状态和网络异常。"""
import shutil
import subprocess
import unittest
from pathlib import Path


HTML = (Path(__file__).resolve().parents[1] / "static/index.html").read_text(encoding="utf-8")
SCRIPT = HTML.split("<script>", 1)[1].split("</script>", 1)[0]
FEATURE = (
    SCRIPT[SCRIPT.index("const esc ="):SCRIPT.index("const STATE_CITIES")]
    + SCRIPT[SCRIPT.index("const shotUrl ="):SCRIPT.index("let pendingShot")]
    + SCRIPT[SCRIPT.index("const addressSources ="):]
)


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class AddressEvidenceUITests(unittest.TestCase):
    def run_js(self, body):
        js = r"""
        const assert = require("node:assert/strict");
        const nodes = {}, timers = new Map(), requests = [];
        let active = true, confirmed = false;
        const prompts = [];
        const confirm = text => { prompts.push(text); return confirmed; };
        const $ = key => nodes[key] ??= {
          dataset: {}, classList:{contains: () => active}, textContent:"", value:"", checked:false,
          writes:0, get innerHTML() { return this.html; },
          set innerHTML(html) { this.writes++; this.html = html; },
        };
        const setTimeout = (fn, ms) => timers.set(fn, ms) && fn;
        const clearTimeout = fn => timers.delete(fn);
        async function advance(ms) {
          assert.equal(timers.size, 1);
          const [[fn, delay]] = timers;
          assert.equal(delay, ms);
          timers.delete(fn);
          await fn();
        }
        const idle = {local_first:true, running:false, steps:{}};
        const running = {...idle, job_id:"a", running:true, address:"123 Main", stage:"network"};
        let reply = idle, status = 200;
        async function fetch(url, options) {
          requests.push({url, ...options});
          if (!reply) throw Error("offline");
          return {ok:status === 200, status, json:async () => reply};
        }
        """ + FEATURE + """
        const submit = () => $("#addressForm").onsubmit({preventDefault(){}});
        (async () => {
        """ + body + """
        })().catch(e => { console.error(e); process.exitCode = 1; });
        """
        subprocess.run(["node", "-"], input=js, text=True, encoding="utf-8", check=True, timeout=10)

    def test_syntax_and_tab(self):
        self.assertIn('data-page="address">地址取证', HTML)
        self.assertIn('if (t.dataset.page === "address") syncAddressEvidence()', SCRIPT)
        checkbox = next(line for line in HTML.splitlines() if 'id="addressRefresh"' in line)
        self.assertIn('type="checkbox"', checkbox)
        self.assertNotIn("checked", checkbox)
        self.assertIn("历史结果未经本次重新核验", HTML)
        for key in ("smarty", "streetview", "opencorporates"):
            self.assertIn(f'id="address-{key}"', HTML)
        subprocess.run(["node", "--check", "-"], input=SCRIPT, text=True, encoding="utf-8",
                       check=True, timeout=10)

    def test_restore_individual_results_and_safe_preview(self):
        self.run_js(r"""
        reply = running;
        await syncAddressEvidence();
        assert.equal($("#addressStart").disabled, true);
        assert.match($("#addressSummary").textContent, /检测网络/);
        reply = {...running, running:false, standard_address:"123 MAIN ST", steps:{
          smarty:{status:"quota", message:'<svg onload="x">'},
          streetview:{status:"pass", screenshot:'maps & "x".png'},
          opencorporates:{status:"fail", message:"6 家", screenshot:"oc.png"},
        }};
        await advance(1500);
        assert.equal(timers.size, 0);
        assert.equal($("#addressStart").disabled, false);
        assert.match($("#addressSummary").textContent, /2\/3[\s\S]*123 MAIN ST/);
        assert.match($("#address-smarty").innerHTML, /额度不足[\s\S]*&lt;svg onload=&quot;x&quot;&gt;/);
        assert.match($("#address-streetview").innerHTML, /maps%20%26%20%22x%22.png&variant=preview/);
        assert.match($("#address-opencorporates").innerHTML, /未通过.*6 家.*data-full="\/api\/screenshot\?path=oc.png"/);
        assert.ok(requests.every(r => r.url === "/api/address-evidence/status"));
        """)

    def test_deduplicate_submission_and_poll_after_disconnect(self):
        self.run_js(r"""
        await syncAddressEvidence();
        $("#addressInput").value = "   ";
        await submit();
        assert.equal(requests.length, 1);
        $("#addressInput").value = "  123 Main  ";
        reply = null;
        await Promise.all([submit(), submit(), syncAddressEvidence()]);
        assert.equal($("#addressStart").disabled, true);
        assert.equal(requests[1].url, "/api/address-evidence/start");
        assert.deepEqual(JSON.parse(requests[1].body), {address:"123 Main", force_refresh:false});
        assert.equal(prompts.length, 0);
        await submit();
        await advance(1500);
        reply = running;
        await advance(3000);
        await submit();
        assert.equal($("#addressNotice").textContent, "");
        active = false;
        await advance(1500);
        assert.equal(timers.size, 0);
        active = true;
        reply = {...running, running:false};
        await syncAddressEvidence();
        assert.equal($("#addressStart").disabled, false);
        assert.equal(requests.filter(r => r.method === "POST").length, 1);
        """)

    def test_old_service_blocks_post_until_local_reuse_is_available(self):
        self.run_js(r"""
        reply = {running:false, steps:{}};
        await syncAddressEvidence();
        assert.match($("#addressNotice").textContent, /正在加载本地复用/);
        assert.equal($("#addressStart").disabled, true);
        assert.equal($("#addressRefresh").disabled, true);
        $("#addressInput").value = "123 Main";
        await submit();
        reply = idle;
        await advance(3000);
        assert.equal($("#addressNotice").textContent, "");
        assert.equal($("#addressStart").disabled, false);
        assert.ok(requests.every(r => r.url === "/api/address-evidence/status"));
        """)

    def test_regenerate_requires_confirmation_once_then_defaults_to_local(self):
        self.run_js(r"""
        await syncAddressEvidence();
        const button = $("#addressStart"), refresh = $("#addressRefresh");
        assert.equal(button.textContent, "查看已有 / 补齐缺图");
        assert.equal(refresh.disabled, false);
        $("#addressInput").value = "123 Main";
        refresh.checked = true;
        refresh.onchange();
        assert.equal(button.textContent, "重新生成截图");
        await submit();
        assert.match(prompts[0], /缓存.*Smarty 查询额度/);
        assert.equal(requests.length, 1);
        assert.equal(button.disabled, false);
        confirmed = true;
        reply = {...running, stage:"local"};
        await Promise.all([submit(), submit()]);
        assert.equal(prompts.length, 2);
        assert.equal(requests.length, 2);
        assert.deepEqual(JSON.parse(requests[1].body), {address:"123 Main", force_refresh:true});
        assert.equal(refresh.checked, false);
        assert.equal(refresh.disabled, true);
        assert.match($("#addressSummary").textContent, /读取本地图片/);
        reply = idle;
        await advance(100);
        assert.equal(refresh.disabled, false);
        assert.equal(button.textContent, "查看已有 / 补齐缺图");
        await submit();
        assert.equal(prompts.length, 2);
        assert.deepEqual(JSON.parse(requests.at(-1).body), {address:"123 Main", force_refresh:false});
        """)

    def test_reused_steps_keep_previews_and_show_original_record_details(self):
        self.run_js(r"""
        reply = {...running, steps:{
          smarty:{status:"pass", screenshot:"smarty.png", cached:true, source:"record",
                  record_id:'353"><svg>', record_seq:3, record_time:"2026-12-19T17:31:29"},
          streetview:{status:"pass", screenshot:"maps.png", cached:true, source:"evidence_cache",
                      record_time:'2026-12-20T11:02:03<svg onload="x">'},
        }};
        await syncAddressEvidence();
        const smarty = $("#address-smarty"), maps = $("#address-streetview");
        const originalWrites = [smarty.writes, maps.writes];
        assert.match(smarty.innerHTML, /成功.*库 ID 353&quot;&gt;&lt;svg&gt;.*复用本地 · 核查记录 #3 · 记录时间 2026-12-19 17:31:29/);
        assert.match(maps.innerHTML, /复用本地 · 历史取证 · 记录时间 2026-12-20 11:02:03&lt;svg onload=&quot;x&quot;&gt;/);
        assert.match(maps.innerHTML, /maps.png&variant=preview.*data-full="\/api\/screenshot\?path=maps.png"/);
        reply.running = false;
        reply.steps.opencorporates = {status:"fail", screenshot:"oc.png", message:"6 家"};
        await advance(1500);
        assert.deepEqual([smarty.writes, maps.writes], originalWrites);
        assert.match($("#address-opencorporates").innerHTML, /未通过.*本次生成.*6 家/);
        assert.match($("#addressSummary").textContent, /3\/3.*复用本地 2 张.*本次生成 1 张/);
        reply.steps.opencorporates = {status:"pass", screenshot:"old.png", cached:true, source:"opencorporates_cache"};
        await syncAddressEvidence();
        assert.match($("#address-opencorporates").innerHTML, /复用本地 · 同址查重缓存/);
        assert.match($("#addressSummary").textContent, /复用本地 3 张.*本次生成 0 张/);
        assert.equal(requests.filter(r => r.method === "POST").length, 0);
        """)

    def test_missing_shot_and_partial_failure(self):
        self.run_js(r"""
        reply = {...running, running:false, steps:{
          smarty:{status:"pass", screenshot:""},
          streetview:{status:"error", message:"获取异常"},
          opencorporates:{status:"pass", screenshot:"oc.png"},
        }};
        await syncAddressEvidence();
        assert.match($("#address-smarty").innerHTML, /有结果，缺截图/);
        assert.match($("#address-streetview").innerHTML, /未取得截图.*获取异常/);
        assert.match($("#address-opencorporates").innerHTML, /成功.*oc.png/);
        assert.match($("#addressSummary").textContent, /1\/3/);
        """)

    def test_broken_preview_uses_original_then_placeholder(self):
        handler = SCRIPT[SCRIPT.index('document.addEventListener("error"'):SCRIPT.index("let gallery = null")]
        self.run_js("""
        let onerror, placeholder;
        const document = {
          addEventListener: (_, fn) => { onerror = fn; },
          createElement: () => ({}),
        };
        """ + handler + """
        const img = {
          tagName:"IMG", dataset:{full:"original"}, src:"preview", getAttribute() { return this.src; },
          closest: key => key === "#addressCards", classList:{contains: () => false},
          replaceWith: node => { placeholder = node; },
        };
        const event = {target:img, stopImmediatePropagation(){}};
        onerror(event);
        assert.equal(img.src, "original");
        assert.equal(placeholder, undefined);
        onerror(event);
        assert.equal(placeholder.textContent, "截图缺失");
        """)

    def test_busy_detail_and_recovery(self):
        self.run_js(r"""
        await syncAddressEvidence();
        $("#addressInput").value = "123 Main";
        status = 409;
        reply = {detail:"核查任务运行中"};
        await submit();
        status = 200;
        reply = idle;
        await advance(500);
        assert.equal($("#addressNotice").textContent, "核查任务运行中");
        assert.equal($("#addressInput").disabled, false);
        assert.equal($("#addressStart").disabled, false);
        assert.equal(timers.size, 0);
        """)
