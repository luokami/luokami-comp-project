"""Manual URL handling uses the same detail result as the subsequent listing checks."""
import unittest
from unittest.mock import Mock, call, patch

from server import browser, pipeline
from server.steps import cbre, cityfeet, commercialcafe, commercialsearch, crexi, loopnet, officespace


SOURCES = (loopnet, cityfeet, crexi, cbre, officespace, commercialcafe, commercialsearch)


def links(source):
    domain = pipeline.FEEDS[source.__name__.split(".")[-1]][2]
    return [f"https://www.{domain}/commercial-property/us/al/birmingham/{i}" for i in (1, 2, 3)]


def listing(**extra):
    return dict(address="101 Main St, Birmingham, AL 35203", phone="2055550102", agent="Jane Example",
                spaces=[{"suite": "A", "monthly": 1400}], photo_urls=["example.jpg"], **extra)


class ManualDetailReuse(unittest.TestCase):
    def test_read_once_keeps_suites_contacts_and_pictures(self):
        for source in SOURCES:
            with self.subTest(source=source.__name__), patch.object(source, "fetch_broker_info") as raw:
                fetch = Mock(side_effect=[listing(screenshot="first.png"), listing()])
                urls = links(source)
                result = pipeline._manual_candidates(
                    [" " + urls[0], urls[0], urls[1]], source.__name__.split(".")[-1], fetch_detail=fetch)
                raw.assert_not_called()
                if source in (loopnet, crexi):
                    self.assertEqual(fetch.call_args_list, [call(urls[0], screenshot=True),
                                                            call(urls[1], screenshot=False)])
                    self.assertEqual(result["screenshot"], "first.png")
                else:
                    self.assertEqual(fetch.call_args_list, [call(urls[0]), call(urls[1])])
                first, second = result["candidates"]
                self.assertEqual([first["listing_url"], second["listing_url"]], urls[:2])
                for key, value in listing().items():
                    self.assertEqual(first[key], value)
                if source in (loopnet, cityfeet):
                    self.assertTrue(first["detail_loaded"])
                else:
                    first["spaces"][0]["monthly"] = 0
                    self.assertEqual(first["_preloaded_detail"], listing(screenshot="first.png"))

    def test_access_restriction_stops_next_link_and_keeps_previous(self):
        for source in SOURCES:
            for signal in ({"blocked": True}, {"auth_required": True}, {"http_status": 429, "retry_after": "30"}):
                with self.subTest(source=source.__name__, signal=signal):
                    fetch = Mock(side_effect=[listing(), signal])
                    urls = links(source)
                    result = source.candidates_from_urls(urls, fetch_detail=fetch)
                    self.assertEqual(fetch.call_count, 2)
                    self.assertTrue(result["blocked"])
                    self.assertEqual(result["status"], "fail")
                    self.assertEqual([d["listing_url"] for d in result["candidates"]], urls[:1])
                    for key, value in signal.items():
                        self.assertEqual(result[key], value)

    def test_untrusted_details_are_not_reused(self):
        for source in SOURCES:
            with self.subTest(source=source.__name__):
                fetch = Mock(side_effect=[listing(gone=True), listing(status="fail"),
                                          listing(unverified_address=True)])
                result = source.candidates_from_urls(links(source), fetch_detail=fetch)
                self.assertEqual(result["candidates"], [])

    def test_cancellation_stops_iteration(self):
        with patch.object(browser, "stop_requested", side_effect=[False, True]):
            fetch = Mock(return_value=listing())
            result = cbre.candidates_from_urls(links(cbre), fetch_detail=fetch)
            fetch.assert_called_once_with(links(cbre)[0])
            self.assertTrue(result["cancelled"])
            self.assertEqual(len(result["candidates"]), 1)
