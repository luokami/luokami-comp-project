"""离线验证核查记录图片加载，不访问本地服务或数据库。"""
import shutil
import subprocess
import unittest
from pathlib import Path


HTML = (Path(__file__).resolve().parents[1] / "static/index.html").read_text(encoding="utf-8")
SCRIPT = HTML.split("<script>", 1)[1].split("</script>", 1)[0]


class ImageFrontendTests(unittest.TestCase):
    def test_image_variants(self):
        for variant in ("thumb", "preview"):
            tag = next(line for line in SCRIPT.splitlines() if f'src="${{shotUrl(p, "{variant}")}}"' in line)
            for attr in ('loading="lazy"', 'decoding="async"', 'data-full="${shotUrl(p)}"'):
                self.assertIn(attr, tag)
        self.assertEqual(SCRIPT.count('img.src = shotUrl(path, "preview")'), 2)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js")
    def test_preview_race_and_fallback(self):
        handlers = SCRIPT[SCRIPT.index("const shotUrl ="):SCRIPT.index("let gallery = null;")]
        js = r"""
        const assert = require("node:assert/strict");
        const nodes = {}, events = {};
        const document = { addEventListener(name, cb) { events[name] = cb; } };
        const $ = id => nodes[id] ??= {style: {}};
        class Image {
          tagName = "IMG";
          dataset = {};
          classes = new Set();
          classList = {
            contains: key => this.classes.has(key),
            toggle: (key, yes) => yes ? this.classes.add(key) : this.classes.delete(key),
          };
          getAttribute(name) { return this[name]; }
          removeAttribute(name) { delete this[name]; }
          replaceWith(img) { nodes["#lightboxImg"] = img; }
        }
        nodes["#lightboxImg"] = new Image();
        """ + handlers + r"""
        const a = new Image();
        a.classes.add("thumb");
        a.complete = true;
        a.naturalWidth = 240;
        a.dataset.full = shotUrl("a & b.jpg");
        a.src = shotUrl("a & b.jpg", "thumb");
        events.click({target: a});
        assert.equal($("#lightboxImg").src, a.src);
        assert.equal($("#lightboxOriginal").href, "/api/screenshot?path=a%20%26%20b.jpg");
        assert.equal(pendingShot.src, shotUrl("a & b.jpg", "preview"));
        const stale = pendingShot.onload;
        a.dataset.full = shotUrl("b.jpg");
        a.src = shotUrl("b.jpg", "thumb");
        events.click({target: a});
        stale();
        assert.equal($("#lightboxImg").src, a.src);
        pendingShot.onload();
        assert.equal($("#lightboxImg").src, shotUrl("b.jpg", "preview"));
        events.click({target: a});
        const late = pendingShot.onload;
        events.keydown({key: "Escape"});
        late();
        assert.equal($("#lightboxImg").src, undefined);
        assert.equal($("#lightbox").style.display, "none");
        events.click({target: a});
        pendingShot.onerror();
        assert.equal(pendingShot.src, a.dataset.full);
        pendingShot.onerror();
        assert.equal(pendingShot, null);
        events.click({target: {id: "lightbox"}});
        assert.equal($("#lightbox").style.display, "none");

        // 只有原图也失败时，才允许复核页的缺图逻辑取消勾选。
        const checkbox = {checked: true};
        a.classes.clear();
        a.src = shotUrl("b.jpg", "preview");
        events.click({target: a});
        assert.equal(pendingShot, null);
        a.closest = id => id === "#reviewShots";
        a.parentElement = {querySelector: () => checkbox};
        $("#reviewShots").querySelector = () => null;
        document.createTextNode = text => ({text});
        let stopped = 0;
        const err = {target: a, stopImmediatePropagation() { stopped++; }};
        events.error(err);
        assert.equal(a.src, a.dataset.full);
        assert.equal(checkbox.checked, true);
        events.error(err);
        assert.equal(stopped, 1);
        assert.equal(checkbox.disabled, true);
        assert.equal(checkbox.checked, false);
        """
        subprocess.run(["node", "-"], input=js, text=True, encoding="utf-8", check=True, timeout=10)
