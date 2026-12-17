"""Time awareness for Indian-market content: sessions, event time, decay and expiry.

Why this module exists: a script that says "aaj market kyun gira" must be about the
session that actually just happened, not about a fall four days ago that an article
re-published today. Everything here is deterministic -- no model is asked to judge
whether information is current, because a model will cheerfully guess.

Three questions it answers:
  1. Which trading session are we in, and which session is the newest *completed* one?
  2. For one piece of research: when did the event happen, how old is it, is it still usable?
  3. For a finished script: is it still true at the moment we are about to publish it?

All timestamps are stored in UTC and shown in IST (Asia/Kolkata).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

PRE_OPEN = time(9, 0)
OPEN = time(9, 15)
CLOSE = time(15, 30)
POST_CLOSE_END = time(16, 0)

# NSE equity holidays. Best-effort defaults: the marketing team should paste the official
# NSE circular list into brand config (market_calendar.holidays) each year. A year that is
# not covered here is reported as unverified rather than silently assumed to be trading.
DEFAULT_HOLIDAYS: dict[int, list[str]] = {
    2026: ["2026-01-26", "2026-02-15", "2026-03-03", "2026-03-04", "2026-03-21", "2026-03-27",
           "2026-04-01", "2026-04-03", "2026-04-14", "2026-05-01", "2026-05-27", "2026-08-15",
           "2026-08-26", "2026-09-14", "2026-10-02", "2026-10-20", "2026-11-09", "2026-11-10",
           "2026-11-24", "2026-12-25"],
    2027: ["2027-01-26", "2027-03-02", "2027-03-26", "2027-04-01", "2027-04-14", "2027-05-01",
           "2027-08-15", "2027-10-02", "2027-12-25"],
}

# How long a piece of information stays usable, by what kind of content it feeds.
# max_age_h: older than this and it must not be presented as current.
# valid_for_h: once a script is written, how long it stays publishable.
POLICIES: dict[str, dict] = {
    "live_market":   {"max_age_h": 3,     "valid_for_h": 2,    "label": "Live market data"},
    "session_move":  {"max_age_h": 20,    "valid_for_h": 16,   "label": "Today's market movement"},
    "breaking":      {"max_age_h": 6,     "valid_for_h": 6,    "label": "Breaking market news"},
    "news":          {"max_age_h": 48,    "valid_for_h": 24,   "label": "Financial news"},
    "social_trend":  {"max_age_h": 72,    "valid_for_h": 48,   "label": "Emerging social trend"},
    "viral":         {"max_age_h": 168,   "valid_for_h": 72,   "label": "Viral content opportunity"},
    "questions":     {"max_age_h": 720,   "valid_for_h": 336,  "label": "Audience questions"},
    "competitor":    {"max_age_h": 720,   "valid_for_h": 336,  "label": "Competitor content"},
    "regulatory":    {"max_age_h": 336,   "valid_for_h": 336,  "label": "SEBI / RBI update"},
    "evergreen":     {"max_age_h": None,  "valid_for_h": None, "label": "Evergreen education"},
}

# Words that tie a claim to a particular moment. If a script contains one of these,
# the supporting research must be from that moment or the script cannot go out.
TIME_WORDS = re.compile(
    r"\b(aaj|today|today's|abhi|right now|just now|is hafte|this week|kal|yesterday|"
    r"tonight|this morning|is waqt|currently|latest|breaking|live)\b", re.I)

# "market fell", "nifty gira" style claims: these are the ones that go stale within hours.
MOVE_WORDS = re.compile(
    r"\b(gir[aei]\w*|fall\w*|fell|crash\w*|tank\w*|slump\w*|slid\w*|slip\w*|plunge\w*|tumbl\w*|"
    r"drag\w*|declin\w*|rall\w*|surg\w*|jump\w*|soar\w*|gain\w*|los[es]\w*|chadh\w*|tut[ae]\w*|"
    r"upar|neeche|record high|all[- ]time high|down \d+|up \d+|"
    r"\d+\s*(?:%|points?|pts?|bps)\s*(?:lower|higher|down|up)|end\w*\s+\w+\s+(?:lower|higher))\b", re.I)

NUMBER = re.compile(r"(?<![\w/])(?:₹\s?)?\d[\d,]*(?:\.\d+)?\s?(?:%|percent|pts?|points|crore|lakh|cr|bn|k)?",
                    re.I)

# "fell" only means a market move when something market-shaped fell. Without this, an
# educational script about avoiding losses reads as a claim about today's session.
MARKET_SUBJECT = re.compile(
    r"\b(nifty|sensex|market|bazaar|bazar|index|indices|stock|share|rupee|sector|bank nifty|"
    r"gold|silver|crude|fii|dii|midcap|smallcap|largecap)\b", re.I)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_ist(dt: datetime) -> datetime:
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(IST)


def aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class MarketCalendar:
    """NSE equity trading days and sessions, in IST."""

    def __init__(self, holidays: dict[int, list[str]] | list[str] | None = None):
        raw = holidays if holidays is not None else DEFAULT_HOLIDAYS
        if isinstance(raw, list):                     # flat list from brand config
            raw = {int(d[:4]): [d] for d in raw} if raw else {}
            merged: dict[int, list[str]] = {}
            for d in (holidays or []):
                merged.setdefault(int(str(d)[:4]), []).append(str(d))
            raw = merged
        self.holidays: dict[int, set[date]] = {
            int(year): {date.fromisoformat(str(d)) for d in days} for year, days in (raw or {}).items()
        }

    def covers(self, d: date) -> bool:
        """False when we have no holiday list for that year, so nothing may claim a session."""
        return d.year in self.holidays

    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays.get(d.year, set())

    def previous_trading_day(self, d: date) -> date:
        probe = d - timedelta(days=1)
        for _ in range(15):
            if self.is_trading_day(probe):
                return probe
            probe -= timedelta(days=1)
        return probe

    def session(self, at: datetime | None = None) -> "SessionInfo":
        ist = to_ist(at or now_utc())
        today, clock = ist.date(), ist.time()
        trading = self.is_trading_day(today)
        if not trading:
            state = "holiday" if today.weekday() < 5 else "weekend"
            last = self.previous_trading_day(today)
        elif clock < PRE_OPEN:
            state, last = "pre_market", self.previous_trading_day(today)
        elif clock < OPEN:
            state, last = "pre_open", self.previous_trading_day(today)
        elif clock < CLOSE:
            state, last = "open", today
        elif clock < POST_CLOSE_END:
            state, last = "post_close", today
        else:
            state, last = "closed", today
        return SessionInfo(state=state, now_ist=ist, today=today, is_trading_day=trading,
                           last_completed=last if state not in ("open",) else None,
                           current_session=today if state in ("open", "post_close", "closed") and trading else None,
                           calendar_verified=self.covers(today))


@dataclass
class SessionInfo:
    state: str                      # pre_market|pre_open|open|post_close|closed|weekend|holiday
    now_ist: datetime
    today: date
    is_trading_day: bool
    last_completed: date | None     # newest session that has finished (None while one is running)
    current_session: date | None    # session that started today, if any
    calendar_verified: bool

    @property
    def reference_session(self) -> date:
        """The session a 'market today' script should be about."""
        return self.current_session or self.last_completed or self.today

    @property
    def market_open(self) -> bool:
        return self.state == "open"

    def describe(self) -> str:
        d = self.reference_session.strftime("%a %d %b %Y")
        if self.state == "open":
            return f"{d} session, still running ({self.now_ist:%H:%M} IST)"
        if self.state in ("post_close", "closed"):
            return f"{d} session, closed"
        if self.state in ("pre_market", "pre_open"):
            return f"before the open; newest completed session is {d}"
        return f"market shut ({self.state}); newest completed session is {d}"

    def as_dict(self) -> dict:
        return {"state": self.state, "now_ist": self.now_ist.isoformat(),
                "reference_session": self.reference_session.isoformat(),
                "market_open": self.market_open, "calendar_verified": self.calendar_verified,
                "description": self.describe()}


# --------------------------------------------------------------------------- research items
RELATIVE_PAST = [
    (re.compile(r"\b(\d+)\s*(?:din|days?)\s*(?:pehle|ago|back)\b", re.I), lambda m: timedelta(days=int(m.group(1)))),
    (re.compile(r"\b(\d+)\s*(?:ghante|hours?|hrs?)\s*(?:pehle|ago|back)\b", re.I),
     lambda m: timedelta(hours=int(m.group(1)))),
    (re.compile(r"\b(\d+)\s*(?:hafte|weeks?)\s*(?:pehle|ago|back)\b", re.I), lambda m: timedelta(weeks=int(m.group(1)))),
    (re.compile(r"\blast\s+(?:month|mahine)\b", re.I), lambda m: timedelta(days=30)),
    (re.compile(r"\blast\s+(?:week|hafte)\b", re.I), lambda m: timedelta(days=7)),
    (re.compile(r"\b(?:kal|yesterday)\b", re.I), lambda m: timedelta(days=1)),
]


def event_time(text: str, published_at: datetime | None) -> tuple[datetime | None, str]:
    """When the thing being described actually happened.

    An article published an hour ago about a crash from last Tuesday is an hour old by
    publication and six days old by event. Content decisions use the event time.
    """
    pub = aware(published_at)
    if pub is None:
        return None, "unknown"
    blob = text or ""
    for pattern, delta in RELATIVE_PAST:
        m = pattern.search(blob)
        if m:
            return pub - delta(m), "relative phrase in text"
    m = re.search(r"\b(?:on|dated)\s+(\d{1,2})\s+([A-Z][a-z]{2,8})\s*(\d{4})?", blob)
    if m:
        try:
            year = int(m.group(3) or pub.year)
            when = datetime.strptime(f"{m.group(1)} {m.group(2)[:3]} {year}", "%d %b %Y").replace(tzinfo=timezone.utc)
            if when <= pub + timedelta(days=1):
                return when, "explicit date in text"
        except ValueError:
            pass
    return pub, "published time"


@dataclass
class Freshness:
    age_hours: float
    event_at: datetime | None
    published_at: datetime | None
    basis: str
    category: str
    state: str                       # fresh|aging|stale|expired|undated
    usable: bool
    reason: str
    session: str | None = None
    valid_until: datetime | None = None

    def as_dict(self) -> dict:
        return {"age_hours": round(self.age_hours, 2), "state": self.state, "category": self.category,
                "usable": self.usable, "reason": self.reason, "basis": self.basis,
                "event_at": self.event_at.isoformat() if self.event_at else None,
                "published_at": self.published_at.isoformat() if self.published_at else None,
                "valid_until": self.valid_until.isoformat() if self.valid_until else None,
                "session": self.session}


def classify(text: str, platform: str = "", category_hint: str | None = None) -> str:
    """Which freshness policy a piece of research falls under."""
    if category_hint in POLICIES:
        return category_hint
    blob = (text or "").lower()
    if re.search(r"\b(sebi|rbi|circular|regulat|monetary policy|mpc)\b", blob):
        return "regulatory"
    if MOVE_WORDS.search(blob) and re.search(r"\b(nifty|sensex|market|bank nifty|rupee|sector)\b", blob):
        return "session_move"
    if re.search(r"\b(breaking|just in|live updates?)\b", blob):
        return "breaking"
    if re.search(r"\b(what is|what are|kya (?:hai|hota|hoti|h)|kaise|how to|how do|explain\w*|guide|"
                 r"basics|beginner|meaning|matlab|difference between|samjh\w*|step by step)\b", blob):
        return "evergreen"
    if platform in ("youtube", "instagram"):
        return "viral"
    return "news"


def assess(*, text: str, published_at: datetime | None, platform: str = "",
           category_hint: str | None = None, at: datetime | None = None,
           calendar: MarketCalendar | None = None) -> Freshness:
    """How old a piece of research is and whether it may still be used as current."""
    now = aware(at) or now_utc()
    cal = calendar or MarketCalendar()
    category = classify(text, platform, category_hint)
    policy = POLICIES[category]
    ev, basis = event_time(text, published_at)
    if ev is None:
        return Freshness(age_hours=float("inf"), event_at=None, published_at=aware(published_at), basis=basis,
                         category=category, state="undated", usable=category == "evergreen",
                         reason="no publication time, so it cannot be dated")
    age = max((now - ev).total_seconds() / 3600, 0.0)
    max_age = policy["max_age_h"]
    sess = cal.session(now)
    if max_age is None:
        return Freshness(age_hours=age, event_at=ev, published_at=aware(published_at), basis=basis,
                         category=category, state="fresh", usable=True,
                         reason="evergreen topic, no decay", session=sess.reference_session.isoformat())
    # Market-move claims are tied to a session, not to a number of hours.
    if category in ("session_move", "live_market"):
        ev_session = to_ist(ev).date()
        same = ev_session == sess.reference_session
        usable = same and age <= max_age
        state = "fresh" if usable else "expired"
        reason = (f"from the {sess.reference_session:%d %b} session" if same
                  else f"describes the {ev_session:%d %b} session, not {sess.reference_session:%d %b}")
        return Freshness(age_hours=age, event_at=ev, published_at=aware(published_at), basis=basis,
                         category=category, state=state, usable=usable, reason=reason,
                         session=ev_session.isoformat(),
                         valid_until=ev + timedelta(hours=policy["valid_for_h"]))
    if age <= max_age * 0.5:
        state, usable = "fresh", True
    elif age <= max_age:
        state, usable = "aging", True
    elif age <= max_age * 3:
        state, usable = "stale", False
    else:
        state, usable = "expired", False
    return Freshness(age_hours=age, event_at=ev, published_at=aware(published_at), basis=basis,
                     category=category, state=state, usable=usable,
                     reason=f"{age:.0f} h old against a {max_age} h limit for {policy['label'].lower()}",
                     session=sess.reference_session.isoformat(),
                     valid_until=ev + timedelta(hours=policy["valid_for_h"]) if policy["valid_for_h"] else None)


# --------------------------------------------------------------------------- finished scripts
@dataclass
class ScriptCheck:
    ok: bool
    severity: str                   # none|warn|block
    issues: list[str] = field(default_factory=list)
    unsourced_numbers: list[str] = field(default_factory=list)
    valid_until: datetime | None = None
    category: str = "evergreen"

    def as_dict(self) -> dict:
        return {"ok": self.ok, "severity": self.severity, "issues": self.issues,
                "unsourced_numbers": self.unsourced_numbers, "category": self.category,
                "valid_until": self.valid_until.isoformat() if self.valid_until else None}


def _numbers(text: str) -> list[str]:
    return [n for n in (m.group(0).strip().rstrip(",.") for m in NUMBER.finditer(text or "")) if n]


def check_script(*, script_text: str, sources: list[dict], at: datetime | None = None,
                 calendar: MarketCalendar | None = None, category: str | None = None) -> ScriptCheck:
    """Can this script be published right now, as written?

    `sources` are the research items behind it: dicts with `published_at` (ISO or datetime),
    optional `event_at`, `title` and `url`. Every figure in a time-sensitive script has to be
    traceable to one of them.
    """
    now = aware(at) or now_utc()
    cal = calendar or MarketCalendar()
    sess = cal.session(now)
    issues: list[str] = []
    severity = "none"
    text = script_text or ""
    cat = category or classify(text)

    def bump(level: str) -> None:
        nonlocal severity
        order = {"none": 0, "warn": 1, "block": 2}
        if order[level] > order[severity]:
            severity = level

    time_claim = bool(TIME_WORDS.search(text))
    move_claim = bool(MOVE_WORDS.search(text)) and bool(MARKET_SUBJECT.search(text))

    newest: datetime | None = None
    source_sessions: set[date] = set()
    source_numbers: set[str] = set()
    for src in sources or []:
        raw = src.get("event_at") or src.get("published_at")
        when = None
        if isinstance(raw, datetime):
            when = aware(raw)
        elif isinstance(raw, str) and raw:
            try:
                when = aware(datetime.fromisoformat(raw.replace("Z", "+00:00")))
            except ValueError:
                when = None
        if when:
            newest = when if newest is None or when > newest else newest
            source_sessions.add(to_ist(when).date())
        source_numbers.update(n.replace(" ", "") for n in _numbers(f"{src.get('title','')} {src.get('summary','')}"))

    if time_claim or move_claim:
        if newest is None:
            issues.append("The script talks about now but no dated source backs it.")
            bump("block")
        else:
            age = (now - newest).total_seconds() / 3600
            if move_claim and sess.reference_session not in source_sessions:
                newest_sess = max(source_sessions)
                issues.append(
                    f"It describes a market move, but the newest source is from the "
                    f"{newest_sess:%d %b} session while the current reference session is "
                    f"{sess.reference_session:%d %b}.")
                bump("block")
            elif age > POLICIES["news"]["max_age_h"]:
                issues.append(f"The newest source is {age:.0f} h old for a script that claims to be current.")
                bump("block")
            elif age > POLICIES["breaking"]["max_age_h"]:
                issues.append(f"The newest source is {age:.0f} h old; re-check before publishing.")
                bump("warn")
        if not sess.calendar_verified:
            issues.append("No verified trading calendar for this year, so the session cannot be confirmed.")
            bump("warn")

    unsourced: list[str] = []
    if time_claim or move_claim:
        for n in _numbers(text):
            key = n.replace(" ", "")
            if key in source_numbers:
                continue
            if re.fullmatch(r"\d{1,2}", key) or re.fullmatch(r"\d+\s?(?:seconds?|sec|minutes?|min)", key, re.I):
                continue                       # durations and list counts are not market figures
            unsourced.append(n)
        if unsourced:
            issues.append("Figures with no matching source: " + ", ".join(sorted(set(unsourced))[:6]))
            bump("block")

    valid_for = POLICIES.get(cat, POLICIES["news"])["valid_for_h"]
    valid_until = (newest or now) + timedelta(hours=valid_for) if valid_for else None
    return ScriptCheck(ok=severity != "block", severity=severity, issues=issues,
                       unsourced_numbers=sorted(set(unsourced)), valid_until=valid_until, category=cat)


def publish_window(category: str, sess: SessionInfo) -> dict:
    """When this kind of content should go out, in plain words for the dashboard."""
    ist = sess.now_ist
    if category in ("live_market", "session_move", "breaking"):
        return {"when": "Within the hour", "detail": "Market-move content is worth little the next morning.",
                "deadline": (ist + timedelta(hours=2)).isoformat()}
    if category == "news":
        return {"when": "Today", "detail": "Publish before tomorrow's open.",
                "deadline": (ist + timedelta(hours=18)).isoformat()}
    if category in ("social_trend", "viral"):
        return {"when": "Next 24-48 h", "detail": "Short-form earns most of its views in the first three days.",
                "deadline": (ist + timedelta(hours=48)).isoformat()}
    if category == "regulatory":
        return {"when": "This week", "detail": "Explainers on rules keep working for days.",
                "deadline": (ist + timedelta(days=7)).isoformat()}
    return {"when": "Any time", "detail": "Evergreen: schedule it where the calendar has a gap.", "deadline": None}
