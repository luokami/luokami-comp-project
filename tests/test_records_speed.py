"""核查记录列表的离线分页、批量选择和旧版兼容回归。"""
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import tests
import run
from server import config, store


class RecordPages(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config, DB_PATH=root / "test.db", SHOTS_DIR=root))
        store.init_db()

    def seed(self, count):
        proof = {"contacts": {"email": {"score": 90, "source": "test"}}}
        trace = {"status": "hit", "steps": [{"name": "test"}]}
        with closing(store._con()) as con:
            con.executemany("""INSERT INTO records
                (created_at,address,address_norm,agent,email,source,conclusion,seq_pass,step3,quality,email_trace)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (
                (f"2026-01-{i % 7 + 1:02d}T01:02:03", f"{i} Test St", str(i), "Avery Reed",
                 "avery@agency.org", "cbre" if i % 2 else "crexi", "通过" if i % 3 else "不通过",
                 i - i // 3 if i % 3 else None, "test" * 1024, json.dumps(proof), json.dumps(trace))
                for i in range(1, count + 1)))
            con.commit()

    def test_hidden_rows_skip_file_checks_but_preserve_selection_and_mail(self):
        self.seed(75)
        full = run.api_records()
        with patch.object(store, "local_shots", wraps=store.local_shots) as shots:
            rows = run.api_records(visible=5)
            self.assertEqual(shots.call_count, 5)
        self.assertEqual(rows[:5], full[:5])
        self.assertLess(len(json.dumps(rows)), len(json.dumps(full)) / 3)
        for row, old in zip(rows[5:], full[5:], strict=True):
            self.assertNotIn("screenshots", row)
            for key in ("id", "seq", "address", "agent", "created_at", "listing_url", "email",
                        "phone", "conclusion", "source"):
                self.assertEqual(row[key], old[key])
            if old["conclusion"] == "通过":
                self.assertEqual(row["direct_links"], old["direct_links"])
                self.assertEqual(row["quality"], old["quality"])

    def test_pages_match_original_filters_and_numbering(self):
        self.seed(75)
        for filters in ({}, {"conclusion": "通过", "keyword": "Test", "source": "CBRE",
                              "date": "2026-01-02", "direct_only": True}, {"keyword": "no such record"}):
            full = run.api_records(**filters)
            first = run.api_records(visible=2, **filters)
            self.assertEqual([(r["id"], r["seq"]) for r in first], [(r["id"], r["seq"]) for r in full])
            self.assertEqual(first[:2], full[:2])
            self.assertEqual(run.api_records(visible=2, offset=2, **filters), full[2:4])
            self.assertEqual(run.api_records(visible=2, offset=100, **filters), [])

    def raw_records(self):
        with closing(store._con()) as con:
            return [tuple(row) for row in con.execute("SELECT * FROM records ORDER BY id")]

    def assert_sorted_pages(self, **filters):
        full = run.api_records(conclusion="通过", **filters)
        expected = [(r["seq"], r["id"]) for r in full]
        self.assertEqual(expected, sorted(expected, reverse=True))
        for size in (1, 2, 5):
            first = run.api_records(conclusion="通过", visible=size, **filters)
            self.assertEqual([(r["seq"], r["id"]) for r in first], expected)
            self.assertEqual(first[:size], full[:size])
            pages = []
            for offset in range(0, len(full), size):
                page = run.api_records(conclusion="通过", visible=size, offset=offset, **filters)
                # offset=0 includes all hidden summaries; later offsets return only full rows.
                if not offset:
                    page = page[:size]
                self.assertEqual(page, full[offset:offset + size])
                pages.extend(page)
            self.assertEqual(pages, full)

    def test_pass_order_handles_future_approvals_new_records_and_filters_without_writes(self):
        self.seed(75)
        store.update_record(3, conclusion="通过")
        new_id = store.insert_record(dict(address="New Test St", source="cbre", conclusion="通过"))
        store.update_record(6, conclusion="通过")
        before = self.raw_records()
        self.assertEqual([r["id"] for r in run.api_records(conclusion="通过")[:3]], [6, new_id, 3])
        for filters in ({}, {"source": "CBRE"}, {"date": "2026-01-07"}, {"keyword": "Test"},
                        {"direct_only": True}, {"source": "crexi", "keyword": "Test", "direct_only": True},
                        {"keyword": "no such record"}):
            with self.subTest(filters=filters):
                self.assert_sorted_pages(**filters)
        self.assertEqual(self.raw_records(), before)

    def test_pass_cursor_uses_fallback_and_tie_breaker(self):
        self.seed(12)
        with closing(store._con()) as con:
            con.executemany("UPDATE records SET seq_pass=? WHERE id=?",
                            [(9, 1), (9, 2), (None, 4), (0, 5), (7, 7), (6, 8), (2, 10), (1, 11)])
            con.commit()
        before = self.raw_records()
        self.assert_sorted_pages()
        self.assertEqual(self.raw_records(), before)

    def test_other_conclusions_and_all_records_keep_physical_id_order(self):
        self.seed(12)
        store.update_record(3, conclusion="通过")
        for conclusion in ("", "不通过", "待人工", "待重试"):
            rows = run.api_records(conclusion=conclusion)
            self.assertEqual([r["id"] for r in rows], sorted((r["id"] for r in rows), reverse=True))
            first = run.api_records(conclusion=conclusion, visible=2)
            self.assertEqual([(r["id"], r["seq"]) for r in first], [(r["id"], r["seq"]) for r in rows])

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js")
    def test_more_keeps_rows_and_hidden_selections_with_new_and_old_servers(self):
        html = Path("static/index.html").read_text(encoding="utf8")
        body = html[html.index("async function loadRecords("):html.index("let editingId =")]
        script = r"""
        const assert = require("node:assert/strict");
        const recPageSize=2;
        let recShownLimit=2, recordsRequest=0, recIdPicked=new Set(), recordIds=new Map(), mailRows=new Map(),
          mailAppliedFilters="", appended="", calls=0, legacy=false, stale=false, alerts=0;
        const nodes={}, $=key=>nodes[key]??={value:"",replaceChildren(){},appendChild(){}};
        const document={querySelectorAll:()=>[],createElement:()=>({
          insertAdjacentHTML(pos,html){appended+=html},remove(){}})};
        const noop=()=>'', mailFilterKey=noop, clearRecIdPicked=()=>recIdPicked.clear(), syncPickAllState=noop,
          renderRecStats=noop, isHistorical=noop, srcChip=noop, contactCell=noop, mailButton=noop,
          qualityDetails=noop, conclusionLabel=noop, isRetry=noop, esc=String, alert=()=>alerts++;
        const rows=[4,3,2,1].map(id=>({id,seq:id,created_at:"2026-01-01",address:"test"+id,screenshots:[]}));
        async function fetch(url) {
          if (!url.startsWith("/api/records?")) return {ok:true,json:async()=>[]};
          calls++;
          const qs=new URLSearchParams(url.split("?")[1]);
          assert.equal(qs.get("visible"),"2");
          if (qs.has("offset")) {
            assert.equal(qs.get("offset"),"2");
            return {ok:true,json:async()=>stale?rows.slice(0,2):rows.slice(2)};
          }
          return {ok:true,json:async()=>legacy?rows:rows.map((r,i)=>i<2?r:{...r,screenshots:undefined})};
        }
        BODY
        (async()=>{
          for (const old of [false,true]) {
            legacy=old; appended=""; calls=0;
            await loadRecords();
            assert.equal(recordIds.size,4);
            recIdPicked.add(1);
            const initial=$("#recordsBody").innerHTML;
            assert.match(initial,/4 条/);
            await $("#recMore").onclick();
            assert.equal($("#recordsBody").innerHTML, initial);
            assert.match(appended,/value="1" checked/);
            assert.doesNotMatch(appended,/test4|📅/);
            assert.equal(calls,old?1:2);
            assert.equal(alerts,0);
          }
          legacy=false; stale=true; appended="";
          await loadRecords();
          recIdPicked.add(1);
          await $("#recMore").onclick();
          assert.equal(alerts,1);
          assert.equal(appended,"");
          assert.equal(recIdPicked.size,0);
        })().catch(err=>{console.error(err);process.exitCode=1});
        """
        subprocess.run(["node", "-"], input=script.replace("BODY", body), text=True,
                       encoding="utf8", check=True, timeout=10)
