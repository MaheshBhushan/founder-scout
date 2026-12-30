"""A Firecrawl server error on one page must not turn into an outreach error loop."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from founder_scout.outreach import Outreacher
from founder_scout.scout import Founder, Scout, Settings, Store

PARKED = '<html><head><title>Contact Support</title></head><body><iframe src="http://parked.test/"></iframe></body></html>'


async def public(_url: str) -> bool:
    return True


async def no_sleep(_seconds: float) -> None:
    return None


class ScrapeFallbackTest(unittest.TestCase):
    def scout(self, site_status: int) -> tuple[Scout, list[str]]:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "api.firecrawl.dev":
                calls.append(request.url.path)
                return httpx.Response(500, json={"error": "internal"})
            return httpx.Response(site_status, text=PARKED, headers={"content-type": "text/html"})

        scout = Scout(Settings(firecrawl_key="test"), store=None, log=lambda _: None)
        scout.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return scout, calls

    def scrape(self, scout: Scout):
        with patch("founder_scout.scout.is_public", public), patch("founder_scout.scout.asyncio.sleep", no_sleep):
            return asyncio.run(scout.scrape("https://parked.example/about/", extract=False, need="ada@example.test"))

    def test_reachable_page_answers_when_firecrawl_fails(self) -> None:
        scout, calls = self.scout(200)
        self.assertEqual(self.scrape(scout), {"markdown": "Contact Support"}, "the parked page's own text, no address")
        self.assertEqual(len(calls), 3, "two retries on a server error, not five")

    def test_unreachable_page_still_reports_the_error(self) -> None:
        scout, _ = self.scout(404)
        with self.assertRaises(httpx.HTTPStatusError):
            self.scrape(scout)


class ErrorRetryTest(unittest.TestCase):
    def test_failed_founders_wait_and_queue_behind_untried_ones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "db.sqlite"))
            out = Outreacher(store, scout=None, log=lambda _: None)
            for n in range(3):
                store.add(Founder(name=f"F{n}", role="Founder", company=f"C{n}", email=f"f{n}@c{n}.test",
                                  email_source=f"https://c{n}.test/team"))
            ids = {f.name: f.id for f in out.pending(10)}
            insert = "INSERT INTO outreach (founder_id, decision, reason, at) VALUES (?, 'error', 'firecrawl 500', ?)"
            store.db.execute(insert, (ids["F2"], "2000-01-01T00:00:00+00:00"))  # failed long ago: retry, but last
            store.db.execute(insert, (ids["F1"], "2999-01-01T00:00:00+00:00"))  # failed just now: wait
            store.db.commit()
            self.assertEqual([f.name for f in out.pending(10)], ["F0", "F2"])
            self.assertEqual(out.backlog().total(), 2)


if __name__ == "__main__":
    unittest.main()
