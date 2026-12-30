"""How a drafting call to the model ends: a draft, a rejected key, a usage limit, or a plain error."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from founder_scout.outreach import DRAFT_SCHEMA, KeyRejected, LimitReached, Outreacher
from founder_scout.scout import Founder, Scout, Settings, Store

DRAFT = {"skip": False, "skip_reason": "", "language": "en", "fit": "fallback", "projects": [], "why_them": "w",
         "subject": "s", "body": "b", "purpose": "p"}


def reply(content: str, finish: str = "stop") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"finish_reason": finish, "message": {"content": content}}]})


def outreacher(tmp_path, response: httpx.Response) -> Outreacher:
    store = Store(str(tmp_path / "db.sqlite"))
    scout = Scout(Settings("key"), store)
    scout.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response))
    out = Outreacher(store, scout, log=lambda _: None)
    out.stencil_key = "k"
    return out


def complete(tmp_path, response: httpx.Response) -> dict:
    return asyncio.run(outreacher(tmp_path, response).complete("system", "user"))


def test_draft_is_returned(tmp_path):
    assert set(DRAFT) == set(DRAFT_SCHEMA["required"])
    assert complete(tmp_path, reply(json.dumps(DRAFT))) == DRAFT


@pytest.mark.parametrize("status", [401, 402, 403])
def test_rejected_key(tmp_path, status):
    with pytest.raises(KeyRejected):
        complete(tmp_path, httpx.Response(status))


@pytest.mark.parametrize("headers, seconds", [({"retry-after": "600"}, 600), ({}, 3600)])
def test_usage_limit_carries_its_end(tmp_path, headers, seconds):
    with pytest.raises(LimitReached) as e:
        complete(tmp_path, httpx.Response(429, headers=headers))
    assert abs(e.value.until - datetime.now(timezone.utc) - timedelta(seconds=seconds)) < timedelta(seconds=5)


@pytest.mark.parametrize("response, error", [
    (reply(json.dumps(DRAFT), finish="length"), RuntimeError),
    (reply('{"skip": false}'), RuntimeError),
    (reply("   "), json.JSONDecodeError),
    (httpx.Response(502), httpx.HTTPStatusError),
])
def test_unusable_reply_is_an_error(tmp_path, response, error):
    with pytest.raises(error):
        complete(tmp_path, response)


def test_usage_limit_pauses_outreach_and_keeps_the_founder(tmp_path):
    out = outreacher(tmp_path, httpx.Response(429))
    for name in ("Ada", "Bo"):
        out.store.add(Founder(name=name, company=name, email=f"{name}@{name}.test", email_source=f"https://{name}.test"))

    async def prepare(f, send):
        await out.complete("system", "user")

    out.prepare = prepare
    assert [r.decision for r in asyncio.run(out.run())] == ["limit_reached"]
    assert out.paused_until()
    assert out.backlog().total() == 2
    assert asyncio.run(out.run()) == []
