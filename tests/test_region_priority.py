"""Bay Area first, then Germany and India together, then Europe, then everyone else."""

from collections import Counter

import pytest

from founder_scout.outreach import Outreacher, Result, region_for, tz_for
from founder_scout.scout import ROTATION, RUN_CYCLE, Founder, Scout, Settings, Store


def person(name: str, location: str, email: str = "", email_type: str = "personal") -> Founder:
    return Founder(name=name, company=name, location=location, email=email or f"{name}@{name}.test",
                   email_type=email_type, email_source="https://x.test")


@pytest.mark.parametrize("location, email, region, tz", [
    ("San Francisco, CA", "", "Bay Area", "America/Los_Angeles"),
    ("Berlin and San Francisco", "", "Bay Area", "America/Los_Angeles"),
    ("Los Angeles, California", "", "Other", "America/Los_Angeles"),
    ("80804 München", "", "Germany", "Europe/Berlin"),
    ("", "a@firma.de", "Germany", "Europe/Berlin"),
    ("Hyderabad, India", "", "India", "Asia/Kolkata"),
    ("Indianapolis, Indiana", "", "Other", "Europe/Berlin"),
    ("Kyiv, Ukraine", "", "Europe", "Europe/Kyiv"),
    ("London, UK", "", "Europe", "Europe/London"),
    ("New York, NY", "", "Other", "America/New_York"),
    ("", "a@startup.ai", "Other", "Europe/Berlin"),
])
def test_region_and_time_zone(location, email, region, tz):
    f = person("a", location, email)
    assert (region_for(f), tz_for(f)) == (region, tz)


def test_pending_order(tmp_path):
    store = Store(str(tmp_path / "db.sqlite"))
    out = Outreacher(store, scout=None, log=lambda _: None)
    sf_failed = person("sffailed", "San Francisco")
    for f in (sf_failed, person("sfinbox", "Palo Alto", email_type="generic"), person("sf", "San Francisco"), person("india", "Pune"),
              person("german", "Berlin"), person("paris", "Paris"), person("nyc", "New York")):
        store.add(f)
    out.record(Result(sf_failed, "remote", "error", "boom"))
    store.db.execute("UPDATE outreach SET at='2020-01-01T00:00:00+00:00'")

    assert [f.name for f in out.pending(10)] == ["sf", "sfinbox", "german", "india", "paris", "nyc", "sffailed"]
    assert [f.name for f in out.pending(1)] == ["sf"]
    assert out.backlog() == Counter({"Bay Area": 3, "Germany": 1, "India": 1, "Europe": 1, "Other": 1})


def test_rotation_passes_over_full_regions(tmp_path):
    store = Store(str(tmp_path / "db.sqlite"))
    scout = Scout(Settings("key"), store)
    region_of = {(topic, city): region for region, topic, city in ROTATION}

    assert [region_of[scout.next_target()] for _ in RUN_CYCLE] == list(RUN_CYCLE)
    store.set("rotation_index", str(len(ROTATION) - 1))  # the last entry is Europe, so this wraps around
    picks = [region_of[scout.next_target({"Germany", "Europe"})] for _ in range(4)]
    assert picks == ["Bay Area", "Bay Area", "India", "Bay Area"]
    assert scout.next_target({"Bay Area", "Germany", "India", "Europe"}) is None
