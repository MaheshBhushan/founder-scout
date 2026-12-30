"""The Decisions API picks the track; an unsure pick or a failed call keeps the default."""

import asyncio
import json

import httpx
import pytest

from founder_scout.outreach import Outreacher, track_text
from founder_scout.scout import Founder, Scout, Settings, Store


def route(tmp_path, f: Founder, respond, key: str = "k") -> tuple[str, list[set[str]]]:
    offered: list[set[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        offered.append(set(json.loads(request.content)["questions"]["route"]["criteria"]))
        return respond(request)

    store = Store(str(tmp_path / "db.sqlite"))
    scout = Scout(Settings("key"), store)
    out = Outreacher(store, scout, log=lambda _: None)
    out.decision_key = key

    async def go() -> str:
        await scout.http.aclose()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as scout.http:
            return await out.route(f, "page text")

    return asyncio.run(go()), offered


def pick(choice: str, confidence: float):
    return lambda _: httpx.Response(200, json={"answers": {"route": {"choice": choice, "confidence": confidence}}})


def timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


SF = Founder(name="Ada Example", company="Shop", location="San Francisco", email="ada@shop.test")
BERLIN = Founder(name="Ada Example", company="Shop", location="Berlin", email="ada@shop.test")
EMPLOYEE = Founder(name="Bo Example", company="Shop", location="Berlin", email="bo@shop.test", kind="employee")


@pytest.mark.parametrize("founder, respond, track", [
    (SF, pick("freelance", 0.9), "freelance"),
    (SF, pick("full_time", 0.6), "full_time"),
    (SF, pick("freelance", 0.59), "remote"),
    (BERLIN, pick("freelance", 0.4), "working_student"),
    (SF, lambda _: httpx.Response(429), "remote"),
    (BERLIN, timeout, "working_student"),
])
def test_track(tmp_path, founder, respond, track):
    assert route(tmp_path, founder, respond)[0] == track


@pytest.mark.parametrize("founder, tracks", [
    (SF, {"freelance", "internship", "full_time"}),
    (BERLIN, {"freelance", "working_student", "internship", "full_time"}),
    (EMPLOYEE, {"working_student", "internship", "full_time"}),
])
def test_only_fitting_tracks_are_offered(tmp_path, founder, tracks):
    assert route(tmp_path, founder, pick("internship", 0.9))[1] == [tracks]


def test_no_key_makes_no_call(tmp_path):
    assert route(tmp_path, SF, pick("freelance", 0.9), key="") == ("remote", [])


def test_work_authorisation_note_only_abroad():
    assert "outside Germany" in track_text(SF, "full_time")
    assert "outside Germany" not in track_text(BERLIN, "full_time")
