import unittest

import httpx

from server.steps.karta_adapter import allowed_image_url, nearby


class KartaAdapterTests(unittest.TestCase):
    def query(self, rows, status=200):
        def serve(request):
            self.assertEqual(request.url.host, "api.kartaview.org")
            self.assertEqual(request.url.params["lng"], "-73.9855")
            self.assertNotIn("Authorization", request.headers)
            return httpx.Response(status, json={"result": {"data": rows}})

        with httpx.Client(transport=httpx.MockTransport(serve)) as client:
            return nearby(client, 40.758, -73.9855)

    def test_public_processed_photo(self):
        row = dict(id="295750463", lat="40.758705", lng="-73.984969", heading="114.62",
                   imageProcUrl="https://cdn.kartaview.org/pr:sharp/encoded",
                   fileurlProc="https://storage9.openstreetcam.org/files/photo/proc/test.jpg",
                   sequence={"username": "example"}, shotDate="2018-08-06 14:00:00")
        photos = self.query([row, row, dict(row, id=2, heading="-1", imageProcUrl=None),
                             dict(row, id=3, lat="nan"), None])
        self.assertEqual(len(photos), 2)
        self.assertEqual(photos[0], dict(id=row["id"], lat=40.758705, lon=-73.984969,
                                         heading=114.62, captured_at=row["shotDate"],
                                         creator="example", url=row["imageProcUrl"]))
        self.assertEqual(photos[1]["url"], row["fileurlProc"])
        self.assertIsNone(photos[1]["heading"])

    def test_no_coverage_and_errors(self):
        self.assertEqual(self.query([]), [])
        with self.assertRaises(httpx.HTTPStatusError):
            self.query([], 429)
        with self.assertRaises(ValueError):
            self.query({})

    def test_reject_other_hosts(self):
        for url in ("http://cdn.kartaview.org/x", "https://cdn.kartaview.org.evil.org/x",
                    "https://storage1.openstreetcam.org@example.org/x", "https://[", None):
            self.assertFalse(allowed_image_url(url))
