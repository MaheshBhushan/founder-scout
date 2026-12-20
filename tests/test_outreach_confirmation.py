"""LLM-drafted outreach must not be queued for sending without a human confirmation."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from founder_scout.outreach import Outreacher, Result
from founder_scout.scout import Founder, Store


def founder() -> Founder:
    return Founder(name="Ada Example", role="Founder", company="Example", email="ada@example.test",
                   email_source="https://example.test/team", id=7)


class OutreachTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Outreacher(Store(str(Path(self.tmp.name) / "db.sqlite")), scout=None, log=lambda _: None)
        self.posted: list[dict] = []

        async def prepare(f, send):
            return Result(f, "remote", "preview", "why", "Subject", "Body"), {"send": send}

        async def post(payload):
            self.posted.append(payload)
            return ("queued" if payload["send"] else "draft_requested"), "https://tracker.test/x"

        self.out.prepare = prepare  # type: ignore[method-assign]
        self.out.post = post  # type: ignore[method-assign]
        self.out.company_contacted = lambda f: False  # type: ignore[method-assign]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_process(self, **kwargs) -> Result:
        return asyncio.run(self.out.process(founder(), **kwargs))


class OutreachConfirmationTest(OutreachTestBase):
    def test_without_confirmation_only_a_draft_is_requested(self) -> None:
        self.assertEqual(self.run_process().decision, "draft_requested")
        self.assertEqual([p["send"] for p in self.posted], [False])

    def test_declined_confirmation_posts_nothing(self) -> None:
        async def no(_):
            return False
        self.assertEqual(self.run_process(confirm=no).decision, "cancelled")
        self.assertEqual(self.posted, [])

    def test_confirmed_draft_is_queued_for_sending(self) -> None:
        seen: list[str] = []

        async def yes(r):
            seen.append(r.body)
            return True
        self.assertEqual(self.run_process(confirm=yes).decision, "queued")
        self.assertEqual(seen, ["Body"])
        self.assertEqual([p["send"] for p in self.posted], [True])


class LoginFailureTest(OutreachTestBase):
    """An expired claude login must not burn founders or pause outreach as a usage limit."""

    LOGIN_ERROR = ("claude exited 1: Failed to authenticate: this login reached its time limit and cannot be renewed. "
                   "Run `claude auth login` to sign in again")

    def setUp(self) -> None:
        super().setUp()
        self.login_ok = False

        async def prepare(f, send):
            if not self.login_ok:
                raise RuntimeError(self.LOGIN_ERROR)
            return Result(f, "remote", "preview", "why", "Subject", "Body"), {"send": send}

        self.out.prepare = prepare  # type: ignore[method-assign]
        self.out.pending = lambda limit: [founder()]  # type: ignore[method-assign]

    def run_outreach(self) -> list[Result]:
        return asyncio.run(self.out.run())

    def test_founder_stays_pending_and_outreach_is_not_paused(self) -> None:
        r = self.run_process(send=True)
        self.assertEqual(r.decision, "login_required")
        self.assertIsNone(self.out.store.db.execute("SELECT 1 FROM outreach WHERE founder_id=7").fetchone())
        self.run_outreach()
        self.assertIsNone(self.out.paused_until())

    def test_alert_posts_once_until_a_draft_succeeds(self) -> None:
        self.assertEqual([r.decision for r in self.run_outreach()], ["login_required"])
        self.assertEqual(self.run_outreach(), [])
        self.login_ok = True
        self.assertEqual([r.decision for r in self.run_outreach()], ["queued"])
        self.login_ok = False
        self.assertEqual([r.decision for r in self.run_outreach()], ["login_required"])


if __name__ == "__main__":
    unittest.main()
