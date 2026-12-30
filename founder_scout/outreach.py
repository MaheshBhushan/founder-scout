"""Outreach stage: draft an email per founder with Claude Code and queue it in the tailor tracker.

Drafting runs `claude -p` in one tool-less turn. The outreach skill's SKILL.md and
the tailor references it names are read from disk on every draft and sent as the
system prompt, so the bot never drifts from them and the identical prefix is cached.
The skill files are long, so this single cached turn replaces a multi-turn tool loop.
The Gemini Decisions API picks what each email asks for: freelance work, a working-student
job, an internship or a full-time role. When it is unsure or unreachable, German companies
get a working-student pitch and everyone else a remote-role pitch.
When no project in the catalog fits the company, the email falls back to
Mahesh's habit of learning a field from first principles.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from .scout import REGION_RANK, REGIONS, Founder, Scout, Store, domain, page_emails

SKILL_DIR = Path.home() / ".claude" / "skills" / "outreach"
REFERENCES = Path.home() / ".claude" / "skills" / "tailor" / "references"
TRACKER_CONFIG = Path.home() / ".config" / "tailor-tracker"
CLAUDE_BIN = os.environ.get("CLAUDE_BIN") or shutil.which("claude") or str(Path.home() / ".local" / "bin" / "claude")
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
CLAUDE_EFFORT = os.environ.get("CLAUDE_EFFORT", "low")
CLAUDE_TIMEOUT = 300
# The skill and the references it names, in the order the skill introduces them.
SKILL_FILES = (SKILL_DIR / "SKILL.md", REFERENCES / "profile.md", REFERENCES / "projects.md", REFERENCES / "style.md")

GERMAN_PLACES = [c.lower() for c in REGIONS["Germany"]] + ["germany", "deutschland", "münchen", "köln", "nürnberg", "frankfurt am main"]

BAY_AREA = ("san francisco", "sf", "bay area", "silicon valley", "palo alto", "mountain view", "menlo park", "redwood city", "sunnyvale",
            "santa clara", "san jose", "cupertino", "san mateo", "burlingame", "foster city", "los altos", "stanford", "berkeley",
            "oakland", "emeryville", "fremont")
# Time zone per place, matched as whole words in the founder's location (first match wins),
# then by the address or website country domain. Unknown places default to Berlin.
PLACE_TZ = [
    (BAY_AREA, "America/Los_Angeles"),
    (("germany", "deutschland", "berlin", "munich", "münchen", "hamburg", "frankfurt", "cologne", "köln", "stuttgart",
      "düsseldorf", "leipzig", "karlsruhe", "dresden", "aachen", "nuremberg", "nürnberg"), "Europe/Berlin"),
    (("london", "united kingdom", "uk", "england", "scotland"), "Europe/London"),
    (("dublin", "ireland"), "Europe/Dublin"), (("lisbon", "portugal"), "Europe/Lisbon"),
    (("paris", "france"), "Europe/Paris"), (("amsterdam", "netherlands"), "Europe/Amsterdam"),
    (("brussels", "belgium"), "Europe/Brussels"), (("zurich", "zürich", "switzerland", "schweiz"), "Europe/Zurich"),
    (("luxembourg",), "Europe/Luxembourg"),
    (("vienna", "wien", "austria"), "Europe/Vienna"), (("madrid", "barcelona", "spain"), "Europe/Madrid"),
    (("milan", "milano", "italy", "italia"), "Europe/Rome"), (("copenhagen", "denmark"), "Europe/Copenhagen"),
    (("stockholm", "sweden"), "Europe/Stockholm"), (("oslo", "norway"), "Europe/Oslo"),
    (("helsinki", "finland"), "Europe/Helsinki"), (("tallinn", "tartu", "estonia"), "Europe/Tallinn"),
    (("latvia",), "Europe/Riga"), (("lithuania",), "Europe/Vilnius"),
    (("warsaw", "poland"), "Europe/Warsaw"), (("prague", "praha", "brno", "czech", "czechia"), "Europe/Prague"),
    (("slovakia",), "Europe/Bratislava"), (("hungary",), "Europe/Budapest"), (("romania",), "Europe/Bucharest"),
    (("bulgaria",), "Europe/Sofia"), (("greece",), "Europe/Athens"), (("croatia",), "Europe/Zagreb"),
    (("slovenia",), "Europe/Ljubljana"), (("serbia",), "Europe/Belgrade"), (("ukraine",), "Europe/Kyiv"),
    (("los angeles", "seattle", "california"), "America/Los_Angeles"),
    (("new york", "boston", "toronto", "miami"), "America/New_York"), (("austin", "texas", "chicago"), "America/Chicago"),
    (("mexico",), "America/Mexico_City"), (("são paulo", "sao paulo", "brazil"), "America/Sao_Paulo"),
    (("india", "bengaluru", *(c.lower() for c in REGIONS["India"])), "Asia/Kolkata"),
    (("singapore",), "Asia/Singapore"), (("tel aviv", "israel"), "Asia/Jerusalem"), (("dubai", "uae"), "Asia/Dubai"),
    (("lagos", "nigeria"), "Africa/Lagos"), (("nairobi", "kenya"), "Africa/Nairobi"),
    (("cape town", "south africa"), "Africa/Johannesburg"), (("sydney", "australia"), "Australia/Sydney"),
    (("tokyo", "japan"), "Asia/Tokyo"), (("seoul", "korea"), "Asia/Seoul"), (("jakarta", "indonesia"), "Asia/Jakarta"),
]
PLACE_TZ_RE = [(re.compile(rf"\b(?:{'|'.join(places)})\b"), tz) for places, tz in PLACE_TZ]
BAY_AREA_RE = PLACE_TZ_RE[0][0]
TLD_TZ = {"de": "Europe/Berlin", "at": "Europe/Vienna", "ch": "Europe/Zurich", "uk": "Europe/London", "fr": "Europe/Paris",
          "nl": "Europe/Amsterdam", "es": "Europe/Madrid", "it": "Europe/Rome", "se": "Europe/Stockholm", "in": "Asia/Kolkata",
          "sg": "Asia/Singapore", "il": "Asia/Jerusalem", "jp": "Asia/Tokyo", "br": "America/Sao_Paulo", "ca": "America/Toronto",
          "be": "Europe/Brussels", "dk": "Europe/Copenhagen", "no": "Europe/Oslo", "fi": "Europe/Helsinki", "ee": "Europe/Tallinn",
          "pl": "Europe/Warsaw", "cz": "Europe/Prague", "ie": "Europe/Dublin", "pt": "Europe/Lisbon"}
# Send window in the recipient's local time, Monday to Friday; slots every SLOT_MINUTES.
MORNING_START, MORNING_END, SLOT_MINUTES, HORIZON_DAYS = (8, 0), (11, 0), 5, 3


def known_tz(f: Founder) -> str | None:
    """The founder's time zone, or None when neither the location nor a country domain tells it."""
    loc = (f.location or "").lower()
    for places, tz in PLACE_TZ_RE:
        if places.search(loc):
            return tz
    for host in (f.email.split("@")[-1], domain(f.company_website or "")):
        tld = host.rsplit(".", 1)[-1] if host else ""
        if tld in TLD_TZ:
            return TLD_TZ[tld]
    return None


def tz_for(f: Founder) -> str:
    return known_tz(f) or "Europe/Berlin"


def region_for(f: Founder) -> str:
    """The REGION_RANK region a founder belongs to; "Other" when it is elsewhere or unknown."""
    if BAY_AREA_RE.search((f.location or "").lower()):
        return "Bay Area"
    tz = known_tz(f) or ""
    if tz == "Europe/Berlin":
        return "Germany"
    if tz == "Asia/Kolkata":
        return "India"
    return "Europe" if tz.startswith("Europe/") else "Other"


# Shared inboxes that never belong to a job or collaboration enquiry.
ROLE_INBOXES = {"sales", "support", "press", "media", "jobs", "careers", "karriere", "bewerbung", "hr", "privacy", "datenschutz", "billing", "legal", "abuse", "security"}

# Appended by code so every email carries the same links. The tracker renders
# [text](url) as a hyperlink in the HTML part and as "text: url" in plain text.
SIGNATURE = (
    "Mahesh Koduri\n+49 1551 0823544\n"
    "[Portfolio](https://mahesh.lol/) | [LinkedIn](https://linkedin.com/in/maheshkoduri/) | [GitHub](https://github.com/MaheshBhushan)"
)

TRACKS = {
    "working_student": (
        "Track: WORKING STUDENT (Germany). Mahesh is enrolled in a German master's programme and can work as a "
        "Werkstudent alongside his studies. The ask is whether they take working students, or a short call about it."
    ),
    "remote": (
        "Track: REMOTE (outside Germany). The ask is whether they would take on Mahesh remotely from Germany (as an "
        "engineer, intern or contractor, whichever suits the company), or a short call. Phrase it in your own words, "
        "tied to what they build; do not use the stock phrase \"remote engineer or intern working from Germany\". "
        "Do not claim work authorisation in their country."
    ),
    "freelance": (
        "Track: FREELANCE. The ask is whether they have a piece of project work Mahesh could take on as a freelancer, or a "
        "short call about it. He works remotely, so their location does not matter. Name one bounded thing he could build for "
        "them that follows from the page text (for example a website, a shop feature, an automation, an integration or an AI "
        "prototype), and back it with one catalog project that shows he can. This replaces the learn-their-domain fallback: "
        "offer something useful to them. Do not ask for a job. Introduce him as a master's student who builds software and "
        "offer the work as a freelance project; never say he is, or already works as, a freelancer. Do not state prices, past clients, a registered business or "
        "a permit, and do not criticise what they have today."
    ),
    "internship": (
        "Track: INTERNSHIP. The ask is whether they take interns, or a short call about it. Mahesh is enrolled in a master's "
        "programme until September 2027. Do not call the internship mandatory and do not claim that a permit covers it."
    ),
    "full_time": (
        "Track: FULL-TIME. The ask is whether they could see a place for Mahesh on the team as a full-time engineer after his "
        "master's ends in September 2027, or a short call about it. State that date. Do not claim he is available full-time "
        "before it."
    ),
}
# Added to the internship and full-time tracks for companies outside Germany.
ABROAD = " The company is outside Germany: he lives in Germany and can work remotely. Do not claim work authorisation in their country."

DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
# Below this the pick is close to a coin toss between two tracks, so the default track is the safer ask.
MIN_ROUTE_CONFIDENCE = 0.6
ROUTES = {
    "freelance": (
        "A small business, agency, consultancy, solo founder or very early company where a bounded piece of outside work fits "
        "better than a hire: a website, an online shop, an automation, an integration, an AI prototype. Software is not its core "
        "product, or the page says it uses freelancers, contractors or partners."
    ),
    "working_student": (
        "A company with an engineering, data or research team that could take a student part-time alongside studies for ongoing "
        "work, and nothing on the page points to internships or open full-time engineering roles."
    ),
    "internship": (
        "The page mentions internships, theses, student or graduate programmes, or research placements, or the company is a "
        "research lab or deep-tech team where a fixed-term project placement fits."
    ),
    "full_time": (
        "The page shows active hiring for permanent engineering, data or AI roles, or a funded, growing software company "
        "building its core engineering team."
    ),
}

# Added for department heads and employees: they cannot hire Mahesh themselves, but they can refer him.
REFERRAL_ASK = (
    "Ask: REFERRAL. The recipient is a {kind} ({role}), not a founder. Do not ask them to hire Mahesh. Open with the "
    "specific work of theirs or their team that the page shows, then ask whether they would be open to referring him "
    "for a role on the track above, or to pointing him to the person who handles it. Keep the ask small and easy to decline."
)

DRAFT_SCHEMA = {
    "type": "object",
    "properties": {
        "skip": {"type": "boolean"},
        "skip_reason": {"type": "string"},
        "language": {"type": "string", "enum": ["en", "de"]},
        "fit": {"type": "string", "enum": ["project", "fallback"]},
        "projects": {"type": "array", "items": {"type": "string"}},
        "why_them": {"type": "string"},
        "subject": {"type": "string"},
        "body": {"type": "string"},
        "purpose": {"type": "string"},
    },
    "required": ["skip", "skip_reason", "language", "fit", "projects", "why_them", "subject", "body", "purpose"],
    "additionalProperties": False,
}

TASK = """Draft one outreach email from Mahesh Koduri to a founder, department head, or employee at a startup, following the outreach skill. The skill's SKILL.md and the tailor references it names (profile.md, projects.md, style.md) are included in full below this task; follow them exactly. Paths such as ../tailor/references/profile.md in the skill refer to those sections.

You only draft. Do not run send.py, do not post to the tracker, do not fetch pages or browse: the recipient details and page text arrive as the user message and are the only evidence about the recipient. Return the JSON object described by the output schema.

The track (freelance, working student, internship, full-time or remote) is given at the top of the recipient details. A REFERRAL ask below the track replaces the hiring ask for non-founders.

Project fit:
- Read what the company builds. Pick one or two projects from projects.md (exact names from the `### name — Language` headings) whose subject matter genuinely overlaps with it, and set fit="project".
- If nothing in the catalog overlaps honestly, set fit="fallback" and projects=[]. The fallback email leads with curiosity: Mahesh learns a field by building it from first principles and refining it until it holds up (for example writing a vector database or an LLM inference engine from scratch to understand them), and he wants to learn their domain the same way. Still cite one such project as evidence, but do not pretend it relates to their product.

Hard rules:
- Every fact about Mahesh comes from the profile or catalog; every fact about the recipient comes from the page text supplied. Never invent metrics, customers or news.
- Body 60 to 120 words, plain text, paragraphs separated by a blank line, ending with a short opt-out line. Do NOT write a closing name, phone number, signature or any links: a fixed signature with Portfolio, LinkedIn and GitHub links is appended automatically. This overrides the skill's closing rule.
- No links or URLs in the body. No attachments.
- Set skip=true (with skip_reason) if the page gives you nothing specific to say about why this person, or the person does not work at the company.
- why_them: one sentence naming the specific thing from their page the email refers to.
- purpose: one internal line for the dashboard, e.g. "Working-student enquiry; fits vektordb (vector search)".

Voice and hook (these override the skill's subject and body structure where they differ):
- Write like one person dashing off a note to another, not like an application. Contractions, short sentences, plain words. Read it aloud: if it sounds like a template or a cover letter, rewrite it.
- Start the body with a greeting line using their first name ("Hi Anna," or the skill's German salutation), then the hook as the first sentence after it.
- The first sentence after the greeting is the hook and shows in the inbox preview. Open on the specific thing from their page itself: a claim they make, a bet they're taking, a tradeoff they chose, a number, a line from a post. React to it with a real opinion or question, e.g. "Pricing per inference instead of per seat is a bold call." Never open with "I read", "I came across", "I saw", "I noticed", "I'm Mahesh", or a compliment.
- Tie the hook to what is moving in their field right now when the page supports it (for example agents moving into production, eval and reliability work, on-device or cheaper inference, AI regulation in the EU, energy flexibility), and only as framing for their own words. Never invent news, trends or numbers about them.
- Introduce Mahesh in half a sentence, folded into the point ("I'm doing an Applied AI master's in Nuremberg"), not as a standalone bio line. Then one concrete proof: the project, what it does, one hard detail or number from the catalog. One project is better than two.
- The ask is low-pressure and answerable in one line, phrased as a question, e.g. "Worth a 15-minute chat?" or "Do you take working students?". One ask only.
- Vary the opt-out wording; keep it to a few words, e.g. "No worries if not." Do not reuse "If this isn't relevant, no reply needed."
- Subject: 2 to 6 words, lowercase except names, reads like a colleague's email, refers to their thing (e.g. "per-inference pricing", "your eval harness"). No "question from a student", no colons, no pitch words, no emojis.
- Banned: "I hope", "I'd love to", "passionate", "excited", "reach out", "leverage", "synergy", "quick question", "touch base", "just wanted", exclamation marks, em dashes.

"""


def system_prompt() -> str:
    """TASK plus the skill and its references, read fresh so edits to them apply on the next draft."""
    parts = [TASK]
    for path in SKILL_FILES:
        label = path.name if path.parent == SKILL_DIR else f"../tailor/references/{path.name}"
        parts.append(f"=== {label} ===\n{path.read_text()}")
    return "\n\n".join(parts)


def track_for(f: Founder) -> str:
    """The default track, used when the router has no confident pick."""
    loc = (f.location or "").lower()
    if any(p in loc for p in GERMAN_PLACES):
        return "working_student"
    if not loc and f.company_website and domain(f.company_website).endswith(".de"):
        return "working_student"
    return "remote"


def track_text(f: Founder, track: str) -> str:
    abroad = track in ("internship", "full_time") and track_for(f) == "remote"
    return TRACKS[track] + (ABROAD if abroad else "")


def ask_for(f: Founder) -> str:
    if f.kind in ("department_head", "employee"):
        return "\n" + REFERRAL_ASK.format(kind=f.kind.replace("_", " "), role=f.role or "role not stated")
    return ""


def project_names(catalog: str) -> set[str]:
    return {m.group(1).strip() for m in re.finditer(r"^### (.+?) — ", catalog, re.M)}


def excerpt_for(text: str, email: str) -> str:
    """The line of page text that contains the address, trimmed to the tracker's 1000 chars."""
    for line in text.splitlines():
        if email in line.lower():
            line = line.strip()
            if len(line) <= 1000:
                return line
            i = line.lower().index(email)
            return line[max(0, i - 400): i + 400]
    return ""


def tracker_setting(env: str, file: str) -> str:
    value = os.environ.get(env, "")
    if not value and (TRACKER_CONFIG / file).exists():
        value = (TRACKER_CONFIG / file).read_text().strip()
    return value.rstrip("/")


@dataclass
class Result:
    founder: Founder
    track: str
    decision: str  # queued | missing_evidence | draft_requested | already_contacted | skipped | error | preview
    reason: str = ""
    subject: str = ""
    body: str = ""
    fit: str = ""
    projects: list[str] | None = None
    url: str = ""
    send_at: str = ""  # UTC ISO time the tracker sends it
    tz: str = ""


# Messages claude prints when its login expired or is missing. These are not usage limits:
# 'this login reached its time limit' contains "limit" but never resets on its own.
LOGIN_MARKERS = ("Failed to authenticate", "Not logged in", "claude auth login", "setup-token")


def login_failed(reason: str) -> bool:
    """True when claude failed because it needs a new login."""
    return "claude" in reason and any(m in reason for m in LOGIN_MARKERS)


RESET_RE = re.compile(r"resets (?:(\w{3} \d{1,2}),? )?(\d{1,2})(?::(\d{2}))?\s*([ap]m)\s*\(([^)]+)\)", re.I)


def limit_reset(reason: str, now: datetime | None = None) -> datetime | None:
    """When a Claude usage limit lifts, from 'session limit · resets 4:10pm (Europe/Berlin)'.

    None when the reason is not a usage limit. An unparseable reset time falls back to one hour.
    """
    if "claude" not in reason or "limit" not in reason or login_failed(reason):
        return None
    now = now or datetime.now(timezone.utc)
    m = RESET_RE.search(reason)
    if not m:
        return now + timedelta(hours=1)
    day, hour, minute, ampm, tz = m.groups()
    try:
        zone = ZoneInfo(tz)
    except Exception:
        return now + timedelta(hours=1)
    hour = int(hour) % 12 + (12 if ampm.lower() == "pm" else 0)
    local = now.astimezone(zone)
    if day:
        d = datetime.strptime(f"{day} {local.year}", "%b %d %Y").date()
    else:
        d = local.date()
    t = datetime(d.year, d.month, d.day, hour, int(minute or 0), tzinfo=zone)
    if t <= local:
        t += timedelta(days=1)
    return t.astimezone(timezone.utc)


class Outreacher:
    def __init__(self, store: Store, scout: Scout, log=print):
        self.store = store
        self.scout = scout
        self.log = log
        self.daily_limit = int(os.environ.get("OUTREACH_DAILY_LIMIT", "30"))
        self.tracker_url = tracker_setting("TAILOR_TRACKER_URL", "url")
        self.tracker_token = tracker_setting("TAILOR_TRACKER_TOKEN", "token")
        self.decision_key = os.environ.get("GEMINI_DECISION_API_KEY", "")
        store.db.execute(
            "CREATE TABLE IF NOT EXISTS outreach (founder_id INTEGER PRIMARY KEY, track TEXT, decision TEXT, reason TEXT, "
            "fit TEXT, projects TEXT, subject TEXT, body TEXT, url TEXT, at TEXT)"
        )
        if "send_at" not in {r[1] for r in store.db.execute("PRAGMA table_info(outreach)")}:
            store.db.execute("ALTER TABLE outreach ADD COLUMN send_at TEXT")
        store.db.commit()

    # ---------- selection ----------

    def booked(self) -> list[datetime]:
        rows = self.store.db.execute("SELECT send_at FROM outreach WHERE decision='queued' AND send_at >= ?",
                                     ((datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),))
        return [datetime.fromisoformat(r[0]) for r in rows if r[0]]

    def scheduled_today(self) -> int:
        today = datetime.now(timezone.utc).date()
        return sum(1 for t in self.booked() if t.date() == today)

    def next_slot(self, tz: str, taken: list[datetime] | None = None) -> datetime | None:
        """Earliest free weekday-morning slot in the recipient's zone within HORIZON_DAYS, at most daily_limit per UTC day."""
        zone, now = ZoneInfo(tz), datetime.now(timezone.utc)
        taken = sorted(self.booked() if taken is None else taken)
        per_day: dict = {}
        for t in taken:
            per_day[t.date()] = per_day.get(t.date(), 0) + 1
        gap = timedelta(minutes=SLOT_MINUTES)
        local_today = now.astimezone(zone).date()
        for d in range(HORIZON_DAYS + 1):
            day = local_today + timedelta(days=d)
            if day.weekday() >= 5:
                continue
            t = datetime(day.year, day.month, day.day, *MORNING_START, tzinfo=zone)
            end = datetime(day.year, day.month, day.day, *MORNING_END, tzinfo=zone)
            while t < end:
                u = t.astimezone(timezone.utc)
                if u > now + timedelta(minutes=2) and per_day.get(u.date(), 0) < self.daily_limit and all(abs(u - b) >= gap for b in taken):
                    return u
                t += gap
        return None

    def paused_until(self) -> datetime | None:
        """The time a hit Claude usage limit lifts, while it is still in the future."""
        v = self.store.get("outreach_paused_until", "")
        t = datetime.fromisoformat(v) if v else None
        return t if t and t > datetime.now(timezone.utc) else None

    def room(self) -> int:
        """Founders that could still be booked: free slots left today (UTC), as a rough count for the UI."""
        return max(0, self.daily_limit - self.scheduled_today())

    # A failed founder is retried, but only after ERROR_RETRY_HOURS and behind everyone
    # untried: one broken page must not take the first slot of every 30-minute run (and
    # post the same Discord error each time).
    ERROR_RETRY_HOURS = 6
    PENDING = ("FROM founders f LEFT JOIN outreach o ON o.founder_id=f.id "
               "WHERE f.email != '' AND f.email_source != '' AND (o.founder_id IS NULL OR "
               f"(o.decision='error' AND o.at < strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now', '-{ERROR_RETRY_HOURS} hours')))")

    def pending(self, limit: int) -> list[Founder]:
        """Founders to email next: by region rank, then personal addresses, then newest. Retries come last."""
        rows = self.store.db.execute(
            f"SELECT f.*, o.founder_id IS NOT NULL AS retry {self.PENDING} ORDER BY f.email_type='personal' DESC, f.id DESC")
        queue = []
        for r in rows:
            d = dict(r)
            retry = d.pop("retry")
            f = Store._row(d)
            queue.append((retry, REGION_RANK[region_for(f)], f))
        queue.sort(key=lambda q: q[:2])  # stable, so the SQL order holds within a rank
        return [f for _, _, f in queue[:limit]]

    def backlog(self) -> Counter[str]:
        """Founders per region with an address that no email has been drafted for yet."""
        return Counter(region_for(Store._row(r)) for r in self.store.db.execute(f"SELECT f.* {self.PENDING}"))

    def founder(self, founder_id: int) -> Founder | None:
        r = self.store.db.execute("SELECT * FROM founders WHERE id=?", (founder_id,)).fetchone()
        return Store._row(r) if r else None

    def record(self, r: Result) -> None:
        self.store.db.execute(
            "INSERT OR REPLACE INTO outreach (founder_id,track,decision,reason,fit,projects,subject,body,url,at,send_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (r.founder.id, r.track, r.decision, r.reason, r.fit, json.dumps(r.projects or []), r.subject, r.body, r.url,
             datetime.now(timezone.utc).isoformat(timespec="seconds"), r.send_at or None),
        )
        self.store.db.commit()

    # ---------- pipeline ----------

    async def route(self, f: Founder, page_text: str) -> str:
        """The track that fits this company, or the default track when the pick is unsure or the API fails."""
        default = track_for(f)
        if not self.decision_key:
            return default
        routes = dict(ROUTES)
        if default != "working_student":
            del routes["working_student"]  # a Werkstudent job needs a German employer
        if f.kind != "founder":
            del routes["freelance"]  # these contacts get a referral ask, which needs a role to refer to
        try:
            r = await self.scout.http.post(DECISIONS_URL, headers={"x-goog-api-key": self.decision_key}, timeout=20, json={
                "model": "gemini-decision-1",
                "input": f"Company: {f.company}\nDescription: {f.company_description}\nRecipient: {f.name}, {f.role}\n"
                         f"Location: {f.location}\n\nPage text:\n{page_text[:4000]}",
                "questions": {"route": {
                    "type": "choice",
                    "instructions": "A software and AI engineer, currently a master's student, wants to write to this company. "
                                    "Which kind of engagement should he propose?",
                    "criteria": routes,
                }},
            })
            r.raise_for_status()
            answer = r.json()["answers"]["route"]
        except httpx.HTTPError as e:
            self.log(f"routing failed for {f.name}, using {default}: {e!r}")
            return default
        track = answer["choice"] if answer["confidence"] >= MIN_ROUTE_CONFIDENCE else default
        self.log(f"routed {f.company or f.name}: {answer['choice']} {answer['confidence']:.2f} -> {track}")
        return track

    async def draft(self, f: Founder, page_text: str, track: str) -> dict:
        catalog_names = project_names((REFERENCES / "projects.md").read_text())
        details = (
            f"{track_text(f, track)}{ask_for(f)}\n\n"
            f"Recipient: {f.name}, {f.role} at {f.company or 'unknown company'}\n"
            f"Location: {f.location or 'unknown'}\nCompany website: {f.company_website or 'unknown'}\n"
            f"Email: {f.email} (listed on {f.email_source})\n"
            f"Company description (from scraping): {f.company_description}\nBio: {f.bio}\n\n"
            f"=== PAGE TEXT from {f.email_source} ===\n{page_text[:12000]}"
        )
        # One turn, no tools: the skill and references arrive as the system prompt, so the
        # model never spends turns reading files and the identical prefix is cached across drafts.
        with tempfile.TemporaryDirectory(prefix="founder-scout-draft-") as tmp:
            system = Path(tmp) / "system.md"
            system.write_text(system_prompt())
            proc = await asyncio.create_subprocess_exec(
                CLAUDE_BIN, "-p", "--output-format", "json", "--json-schema", json.dumps(DRAFT_SCHEMA),
                "--system-prompt-file", str(system), "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
                "--model", CLAUDE_MODEL, "--effort", CLAUDE_EFFORT, "--no-session-persistence",
                # An empty directory, so no CLAUDE.md is discovered into the prompt.
                cwd=tmp,
                # Drop any API key so claude uses the claude.ai login instead.
                env={k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(details.encode()), CLAUDE_TIMEOUT)
            except asyncio.TimeoutError:
                proc.kill()
                raise RuntimeError("claude timed out")
        res = json.loads(out) if out.strip() else {}
        # Newer CLIs print a list of events; the final one is the result.
        res = res[-1] if isinstance(res, list) and res else res
        d = None if proc.returncode or res.get("is_error") else res.get("structured_output")
        if not d:
            raise RuntimeError(f"claude exited {proc.returncode}: {res.get('result') or err.decode(errors='replace')[-300:]}")
        d["projects"] = [p for p in d["projects"] if p in catalog_names]
        if d["fit"] == "project" and not d["projects"]:
            d["fit"] = "fallback"
        return d

    async def prepare(self, f: Founder, send: bool) -> tuple[Result, dict | None]:
        track = track_for(f)
        # Re-fetch the page: the address must still be printed there, and the excerpt comes from the live page.
        data = await self.scout.scrape(f.email_source, extract=False, need=f.email.lower())
        text = data.get("markdown") or ""
        if f.email.lower() not in page_emails(text):
            return Result(f, track, "skipped", "address no longer on its source page"), None
        track = await self.route(f, text)
        d = await self.draft(f, text, track)
        if d["skip"]:
            return Result(f, track, "skipped", d["skip_reason"]), None
        body = d["body"].strip()
        # Drop any sign-off the model wrote anyway, then append the fixed signature.
        body = re.split(r"\n\s*(?:Best|Kind regards|Regards|Cheers|Thanks|Viele Grüße|Beste Grüße|Mit freundlichen Grüßen)?,?\s*\n?\s*Mahesh Koduri\b", body)[0].rstrip()
        d["body"] = f"{body}\n\n{SIGNATURE}"
        words = len(body.split())
        if not 50 <= words <= 170:
            return Result(f, track, "skipped", f"draft body was {words} words"), None
        payload = {
            "to_email": f.email.lower(),
            "to_name": f.name,
            "to_company": f.company or None,
            "to_role": f.role or None,
            "purpose": d["purpose"][:500],
            "source_url": f.email_source,
            "source_excerpt": excerpt_for(text, f.email.lower()),
            "campaign": f"founder-scout-{track}" + ("-referral" if f.kind in ("department_head", "employee") else ""),
            "subject": d["subject"][:300],
            "body": d["body"],
            "send": send,
        }
        return Result(f, track, "preview", d["why_them"], d["subject"], d["body"], d["fit"], d["projects"]), payload

    async def post(self, payload: dict) -> tuple[str, str]:
        r = await self.scout.http.post(
            f"{self.tracker_url}/api/outreach",
            json=payload,
            # Cloudflare answers default library user agents with error 1010.
            headers={"authorization": f"Bearer {self.tracker_token}", "user-agent": "founder-scout/1"},
        )
        if r.status_code >= 400:
            try:
                err = r.json()["error"]
                detail = "; ".join(err.get("details") or []) or err.get("message", "")
            except (ValueError, KeyError):
                detail = r.text[:200]
            raise RuntimeError(f"tracker HTTP {r.status_code}: {detail}")
        body = r.json()
        return body["outreach"], body.get("url", "")

    def company_contacted(self, f: Founder) -> bool:
        """One email per company: match on company name or on the address's domain."""
        email_domain = f.email.split("@")[-1].lower()
        row = self.store.db.execute(
            "SELECT 1 FROM outreach o JOIN founders x ON x.id=o.founder_id WHERE o.decision IN ('queued','already_contacted') AND x.id != ? "
            "AND ((x.company != '' AND lower(x.company)=lower(?)) OR lower(substr(x.email, instr(x.email,'@')+1))=?) LIMIT 1",
            (f.id or -1, f.company or "", email_domain),
        ).fetchone()
        return row is not None

    async def process(self, f: Founder, dry_run: bool = False,
                      confirm: Callable[[Result], Awaitable[bool]] | None = None, send: bool = False) -> Result:
        """Draft one founder's email and hand it to the tracker.

        Emails are LLM-drafted from scraped page text, so nothing is sent without a human
        reading it first. Without ``confirm`` the tracker stores a draft (``send: false``) for
        review on its dashboard. With ``confirm``, the drafted email is shown to the caller
        and queued for sending only when ``confirm`` returns True. ``send=True`` queues it
        for its morning slot without a confirmation (used by auto-outreach).
        """
        send = send or confirm is not None
        local = f.email.split("@")[0].lower()
        if local in ROLE_INBOXES or self.company_contacted(f):
            result = Result(f, track_for(f), "skipped", "role inbox" if local in ROLE_INBOXES else "company already contacted")
            if not dry_run:
                self.record(result)
            self.log(f"outreach {f.name} <{f.email}>: skipped {result.reason}")
            return result
        tz = tz_for(f)
        slot = self.next_slot(tz)
        if slot is None:
            # Every morning slot in the horizon is booked; stay pending for a later run.
            return Result(f, track_for(f), "deferred", f"no free morning slot in the next {HORIZON_DAYS} days", tz=tz)
        try:
            result, payload = await self.prepare(f, send)
            result.tz = tz
            if payload and confirm is not None and not dry_run and not await confirm(result):
                # Declined or timed out: nothing is posted or recorded, so the founder stays pending.
                result.decision, result.reason = "cancelled", "not confirmed by a human"
                self.log(f"outreach {f.name} <{f.email}>: cancelled before sending")
                return result
            if payload:
                payload["send_at"] = result.send_at = slot.isoformat(timespec="seconds")
            if payload and not dry_run:
                result.decision, result.url = await self.post(payload)
        except (httpx.HTTPError, RuntimeError, json.JSONDecodeError, sqlite3.Error) as e:
            result = Result(f, track_for(f), "error", str(e)[:300])
            if login_failed(result.reason):
                # Not the founder's fault: record nothing, so they stay pending at the head of the queue.
                result.decision = "login_required"
                self.log(f"outreach {f.name} <{f.email}>: claude login required; founder kept pending")
                return result
        if not dry_run:
            self.record(result)
        when = f" at {datetime.fromisoformat(result.send_at).astimezone(ZoneInfo(tz)):%a %H:%M} {tz}" if result.send_at else ""
        self.log(f"outreach {f.name} <{f.email}> [{result.track}/{result.fit or '-'}]: {result.decision}{when} {result.reason}")
        return result

    async def run(self, limit: int | None = None) -> list[Result]:
        """Draft emails for pending founders and queue each in its own morning send slot."""
        if self.paused_until():
            return []
        results = []
        for f in self.pending(limit if limit is not None else self.daily_limit):
            r = await self.process(f, send=True)
            if r.decision == "deferred":
                self.log(f"outreach paused: {r.reason}; {self.backlog().total()} founders wait for free slots")
                break
            if r.decision == "login_required":
                # Report it once; later runs stay quiet until a draft succeeds again.
                if not self.store.get("outreach_login_required"):
                    self.store.set("outreach_login_required", r.reason)
                    results.append(r)
                break
            if r.decision in ("queued", "draft_requested") and self.store.get("outreach_login_required"):
                self.store.set("outreach_login_required", "")
            results.append(r)
            reset = limit_reset(r.reason) if r.decision == "error" else None
            if reset:
                # Claude usage limit: the rest stay pending until it lifts.
                self.store.set("outreach_paused_until", reset.isoformat())
                break
        return results
