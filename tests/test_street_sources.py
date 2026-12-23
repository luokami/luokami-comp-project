import io
import tempfile
import unittest
from pathlib import Path
from PIL import Image
from unittest.mock import patch
import httpx
import tests
from server import pipeline
from server.steps import street_sources as sources, streetview as sv


ADDRESS = "9150 Chesapeake Dr, San Diego CA 92123"
MISSING = dict(status="suspect", message="Google Maps 访问失败", detail={}, maps_access={"kind": "busy"})


class StreetBatches(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network")))
        self.enterContext(patch.object(sources, "_pause", {}))
        self.enterContext(patch.object(sources, "_calls", sources.deque()))
        self.enterContext(patch.object(sources, "locate", return_value=(32.8, -117.0)))
        self.enterContext(patch.object(sources.httpx, "Client"))
        rows = [dict(id=str(i), lat=32.8 + i / 10000, lon=-117.0, heading=180,
                     captured_at="2025-06-01", creator="synthetic") for i in range(1, 8)]
        self.lookup = self.enterContext(patch.object(sources, "mapillary", return_value=rows))
        self.karta = self.enterContext(patch.object(sources.karta_adapter, "nearby", return_value=rows))
        self.download = self.enterContext(patch.object(
            sources, "download", side_effect=lambda _, src, item, *args: f"{src}-{item['id']}"))
        self.report = []
        self.stop = False

    def batches(self, **kw):
        stream = sources.batches(ADDRESS, "r1", lambda: self.stop, self.report, **kw)
        self.addCleanup(stream.close)
        return stream

    def test_lazy_two_batches_and_independent_karta_fallback(self):
        stream = self.batches()
        first, paths = next(stream)
        self.assertEqual((first, self.download.call_count), ("Mapillary", 3))
        self.karta.assert_not_called()
        second, more = next(stream)
        self.assertEqual((second, len(set(paths + more))), ("Mapillary", 6))
        self.lookup.assert_called_once()
        self.karta.assert_not_called()
        self.assertEqual([x["batch"] for x in self.report], [1, 2])
        self.assertEqual([x["id"] for x in self.report[1]["views"]], [p.split("-")[1] for p in more])
        self.assertEqual(list(stream), [("KartaView", [p.replace("Mapillary", "KartaView") for p in paths])])
        self.assertEqual(len(sources._calls), 1)

    def test_stop_after_first_batch(self):
        stream = self.batches()
        next(stream)
        self.stop = True
        self.assertEqual(list(stream), [])
        self.assertEqual(self.download.call_count, 3)
        self.karta.assert_not_called()

    def test_cooldown_after_partial_success_keeps_images(self):
        response = httpx.Response(429, request=httpx.Request("GET", "https://example.invalid/"))
        def download(_, source, item, *args):
            if source == "Mapillary" and self.download.call_count == 2:
                response.raise_for_status()
            return "shot"
        self.download.side_effect = download
        self.assertEqual(list(self.batches()), [("Mapillary", ["shot"]), ("KartaView", ["shot"] * 3)])
        self.assertFalse(sources.reserve("Mapillary"))
        self.assertEqual(self.report[0]["error"], "HTTP 429")
        self.assertEqual(self.download.call_count, 5)

    def test_previous_views_match_only_same_source_id_and_heading(self):
        self.lookup.return_value[0]["pano"] = True
        previous = ["r1_photo_sv_ok_32.800100_-117.000000_90_Mapillary-1_123.jpg",
                    "r1_maps_review_32.800200_-117.000000_180_Mapillary-2_123.jpg"]
        result = list(self.batches(exclude=previous))
        self.assertEqual(self.report[0]["views"][0]["angle"], 270)
        self.assertIn("Mapillary-1", result[0][1])
        self.assertNotIn("Mapillary-2", result[0][1] + result[1][1])
        self.assertIn("KartaView-2", result[-1][1])


class StreetSupplement(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sv, "_maps_cancelled", return_value=False))
        self.real_credit = sources.credit
        self.credit = self.enterContext(patch.object(sources, "credit"))
        self.used = []

        def batches(address, tag, cancelled, report, *, exclude=()):
            for source in ("Mapillary", "KartaView"):
                self.used.append(source)
                report.append(dict(source=source, views=[]))
                yield source, ["frame"]
        self.enterContext(patch.object(sources, "batches", batches))

    def check(self, primary, *responses):
        with patch.object(sv, "_assess_views", side_effect=responses):
            return sv.supplement_street(ADDRESS, "r1", ["original"], primary, pipeline._street_conflict)

    def test_only_after_google_failure(self):
        for primary in (dict(status="pass"), dict(status="fail"),
                        dict(MISSING, detail={"visible_number": "9210"}),
                        dict(MISSING, detail={"listing_use": "non_office"}),
                        dict(MISSING, business={"status": "fail"}),
                        dict(MISSING, message="DeepSeek 对比调用失败"),
                        dict(MISSING, maps_access={"kind": "stopped"})):
            self.assertIs(self.check(primary), primary)
        self.assertFalse(self.used)

    def test_short_circuit(self):
        result = self.check(MISSING, dict(status="pass", message="ok", detail={}))
        self.assertEqual(self.used, ["Mapillary"])
        self.assertEqual(result["detail"]["street_source"], "Mapillary")
        self.assertEqual(result["status"], "pass")

    def test_secondary_and_uncertain(self):
        uncertain = dict(status="suspect", message="看不清", detail={"conclusion": "suspect"})
        result = self.check(MISSING, dict(uncertain), dict(uncertain))
        self.assertEqual(self.used, ["Mapillary", "KartaView"])
        self.assertTrue(pipeline._street_unavailable(result))
        self.assertEqual(result["maps_access"], MISSING["maps_access"])
        result = self.check(MISSING, dict(uncertain), dict(status="pass", message="ok", detail={}))
        self.assertEqual(result["detail"]["street_source"], "KartaView")

    def test_conflict_survives_credit_failure(self):
        self.credit.side_effect = OSError("disk")
        result = self.check(MISSING, dict(status="suspect", message="错楼", detail={"visible_number": "9060"}))
        self.assertTrue(pipeline._street_conflict(ADDRESS, result))
        self.assertEqual(self.used, ["Mapillary"])
        self.assertFalse(result["screenshot"])

    def test_exact_address(self):
        def lookup(matched):
            row = dict(matchedAddress=matched, coordinates=dict(y=32.8, x=-117.1))
            with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(
                    200, json={"result": {"addressMatches": [row]}}))) as client:
                return sources.locate(client, ADDRESS)
        self.assertEqual(lookup("9150 CHESAPEAKE DR, SAN DIEGO, CA, 92123"), (32.8, -117.1))
        self.assertIsNone(lookup(ADDRESS.replace("9150", "9151")))
        self.assertIsNone(lookup(ADDRESS.replace("92123", "92124")))

    def test_panorama_and_wrong_direction(self):
        row = dict(lat=32.8001, lon=-117, heading=0, captured_at="2024")
        point = (32.8, -117)
        self.assertFalse(sources.ranked([row, dict(row, heading=None)], point))
        self.assertEqual([v["delta"] for v in sources.ranked([dict(row, pano=True)], point)], [-90, 90])

    def test_token_stays_at_graph(self):
        def handler(req):
            self.assertEqual(req.url.host, "graph.mapillary.com")
            self.assertNotIn("test-key", str(req.url))
            self.assertEqual(req.headers["authorization"], "OAuth test-key")
            return httpx.Response(302, headers={"location":"https://example.com/"})
        with httpx.Client(transport=httpx.MockTransport(handler)) as client, \
                patch.object(sources, "token", return_value="test-key"), self.assertRaises(httpx.HTTPStatusError):
            sources.mapillary(client, 32, -117)

    def test_export_format_and_credit_after_selection(self):
        from server import excel_export
        data = io.BytesIO()
        Image.linear_gradient("L").resize((800, 400)).save(data, "JPEG")
        item = dict(id="123", url="https://example.com/test", lat=32.8, lon=-117.1,
                    captured_at="2025-01-07", creator="test", heading=0, delta=-90, pano=True)
        with tempfile.TemporaryDirectory() as tmp, httpx.Client(transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=data.getvalue()))) as client:
            path = sources.download(client, "Mapillary", item, Path(tmp), "r1", lambda: False, {})
            self.assertTrue(excel_export.is_street_photo(Path(path).name))
            selected, _ = sv._select_views([path], [1])
            self.assertTrue(excel_export._APPROVED.fullmatch(Path(selected[0]).name))
            with Image.open(selected[0]) as im:
                original = im.height
            self.real_credit([path], dict(source="Mapillary", views=[item]))
            with Image.open(selected[0]) as im:
                self.assertEqual(im.height, original + 38)
