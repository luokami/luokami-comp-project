import json
import sqlite3
import tempfile
import unittest
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
import tests
import run
from server import config,store


class RecordDetailLoadingTests(unittest.TestCase):
    def test_single_detail_matches_list_and_never_scans_all_records(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(config,DB_PATH=root/'test.db',SHOTS_DIR=root))
        store.init_db()
        rid=store.insert_record({"address":"123 Example St, Birmingham, AL","agent":"Jane Doe"})
        other=store.insert_record({"address":"456 Other St, Birmingham, AL"})
        image=root/f"r{rid}_maps_review_view.png"
        image.write_bytes(b"test")
        store.update_record(rid,screenshots=[str(image)],quality={"street_export":{image.name:False}})
        con=sqlite3.connect(config.DB_PATH)
        try:
            con.execute("update records set email_trace=? where id=?",
                        (json.dumps({"status":"miss","steps":[]}),rid))
            con.commit()
        finally:
            con.close()
        expected=next(r for r in run.api_records() if r["id"]==rid)
        expected.pop("seq",None)
        with patch.object(store,"list_records",side_effect=AssertionError("full scan")):
            client=TestClient(run.app)
            result=client.get(f"/api/records/{rid}")
            self.assertEqual(result.status_code,200)
            self.assertEqual(result.json(),expected)
            self.assertEqual(client.get("/api/records/999999").status_code,404)
        self.assertEqual(store.get_record(other)["address"],"456 Other St, Birmingham, AL")

    def test_frontend_single_record_request(self):
        text=Path('static/index.html').read_text(encoding='utf8')
        start=text.index("async function loadOneRecord")
        body=text[start:text.index("window.openRecModal",start)]
        self.assertIn('"/api/records/" + encodeURIComponent(id)',body)
        self.assertNotIn('fetch("/api/records")',body)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js")
    def test_edit_only_fetches_requested_row_and_never_changes_conclusion(self):
        text=Path('static/index.html').read_text(encoding='utf8')
        for removed in ('id="addRecBtn"', 'id="mConclusion"', 'id="mReviewed"', 'openRecModal(null)'):
            self.assertNotIn(removed,text)
        script=text[text.index("let editingId ="):text.index("/* ---------- 查看图片与导出选图")]
        test=r"""
        const assert=require('node:assert/strict'), vm=require('node:vm');
        const nodes={},calls=[],alerts=[];
        let release, saved;
        const context={
          $:key=>nodes[key]??={style:{},addEventListener(){}},
          alert:msg=>alerts.push(msg),
          loadRecords(){},
          fetch:async (url, options)=>{
            calls.push(url);
            if (options.method === 'PUT') {
              saved = JSON.parse(options.body);
              return {ok:true};
            }
            if (url.endsWith('/1')) await new Promise(resolve=>{release=resolve;});
            return {status:url.endsWith('999')?404:200,ok:true,
              json:async()=>({address:url.endsWith('/1')?'Stale':'Test office', conclusion:'通过',reviewed:1})};
          },
        };
        context.window=context;
        vm.createContext(context);
        vm.runInContext(SCRIPT,context);
        (async()=>{
          await context.openRecModal(null);
          assert.equal(calls.length,0);
          assert.notEqual(nodes['#recModal'].style.display,'flex');
          const stale = context.openRecModal(1);
          await context.openRecModal(2);
          release();
          await stale;
          assert.deepEqual(calls,['/api/records/1','/api/records/2']);
          assert.equal(nodes['#recModal'].style.display,'flex');
          assert.equal(nodes['#mAddress'].value,'Test office');
          nodes['#mNotes'].value='updated';
          await nodes['#recSave'].onclick();
          assert.equal(calls.at(-1),'/api/records/2');
          assert.equal(saved.notes,'updated');
          for (const key of ['conclusion','reviewed','manual_review']) assert.ok(!(key in saved));
          await context.openRecModal(999);
          assert.equal(alerts.length,1);
          assert.equal(nodes['#mAddress'].value,'Test office');
        })().catch(e=>{console.error(e);process.exitCode=1});
        """
        test=test.replace("SCRIPT",json.dumps(script,ensure_ascii=False),1)
        subprocess.run(['node','-'],input=test,text=True,encoding='utf8',check=True,timeout=10)
