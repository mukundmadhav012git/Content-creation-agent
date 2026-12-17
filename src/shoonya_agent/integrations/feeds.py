"""Keyless research sources: RSS from exchanges, regulators, publishers and Google Trends.

None of these need an API key or an account, and all of them are feeds the publisher
offers for machine reading. They replace the platforms that closed in 2026 (Reddit's
public API and RSS) and the ones that cost money (X) or need an approved Meta app
(Instagram, Threads).

What each one is for:
  NSE archive RSS      filings, results, board meetings, circulars -> same-day explainers
  SEBI / RBI RSS       rule changes -> compliance-safe educational content
  Publisher RSS        ET, Mint, Moneycontrol, Business Standard -> what the market is reacting to
  Google Trends RSS    what India is searching for right now (mostly non-finance, so filtered)
  Google News RSS      broad sweep by keyword; OFF by default, see GoogleNewsSource
  Wikipedia pageviews  slow-moving demand for evergreen topics (SIP, IPO, F&O...)

Nothing here is scraped: every URL is a feed or a documented public API. NSE's /api/
JSON endpoints are deliberately not used; they are disallowed in robots.txt and blocked
for cloud servers.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus, urlparse, urlunparse

import httpx

from ..freshness import IST
from .base import SocialItem

log = logging.getLogger(__name__)

# Several publishers' firewalls reject any User-Agent that does not look like a browser,
# so the string starts with the conventional prefix and then says plainly who we are.
UA = ("Mozilla/5.0 (compatible; ShoonyaContentAgent/1.3; +https://shoonya-content-agent.onrender.com; "
      "marketing research; contact: marketing@finvasia.com)")

NS = {"ht": "https://trends.google.com/trending/rss",
      "atom": "http://www.w3.org/2005/Atom",
      "dc": "http://purl.org/dc/elements/1.1/"}


# --------------------------------------------------------------------------- helpers
def parse_date(raw: str | None) -> datetime | None:
    """Feed timestamps come in at least four shapes; NSE's carries no zone and is IST."""
    if not raw:
        return None
    raw = raw.strip()
    try:                                            # RFC 2822: "Wed, 16 Dec 2026 08:00:00 -0800"
        dt = parsedate_to_datetime(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass
    for fmt, zone in (("%d-%b-%Y %H:%M:%S", IST),    # NSE: "16-Dec-2026 21:49:36"
                      ("%d-%b-%Y %H:%M", IST),
                      ("%d %b %Y %H:%M:%S", IST),
                      ("%Y-%m-%d %H:%M:%S", timezone.utc),
                      ("%d-%m-%Y", IST), ("%d %b %Y", IST)):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=zone).astimezone(timezone.utc)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def strip_html(text: str | None) -> str:
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = (text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<")
            .replace("&gt;", ">").replace("&quot;", '"').replace("&#39;", "'"))
    return re.sub(r"\s+", " ", text).strip()


TRACKING = re.compile(r"^(utm_|fbclid|gclid|igshid|ref_?src|mc_)", re.I)


def canonical_url(url: str | None) -> str:
    """Same story from two feeds should produce the same key."""
    if not url:
        return ""
    try:
        p = urlparse(url.strip())
    except ValueError:
        return url.strip()
    query = "&".join(q for q in (p.query or "").split("&") if q and not TRACKING.match(q.split("=")[0]))
    path = p.path.rstrip("/")
    return urlunparse(("https", p.netloc.lower().removeprefix("www."), path, "", query, ""))


def item_id(prefix: str, url: str, title: str) -> str:
    base = canonical_url(url) or (title or "")
    return f"{prefix}-{hashlib.sha1(base.encode('utf-8', 'ignore')).hexdigest()[:16]}"


def matches(text: str, terms: list[str]) -> bool:
    low = (text or "").lower()
    return any(t.lower() in low for t in terms if t)


class Fetcher:
    """One HTTP client for every feed: short timeouts, polite retries, ETag caching.

    Render's free instance has 512 MB and sleeps, so each call is capped and the whole
    research run has to finish in about two minutes.
    """

    def __init__(self, timeout: float = 15.0, max_bytes: int = 4_000_000):
        self.http = httpx.Client(timeout=httpx.Timeout(timeout, connect=5.0),
                                 headers={"User-Agent": UA, "Accept": "application/rss+xml, application/xml, */*"},
                                 follow_redirects=True)
        self.max_bytes = max_bytes
        self._cache: dict[str, tuple[str | None, str | None, str]] = {}   # url -> (etag, last_modified, body)
        self.health: dict[str, dict] = {}

    def get(self, url: str, *, tries: int = 3, timeout: float | None = None) -> str | None:
        etag, modified, cached = self._cache.get(url, (None, None, ""))
        headers = {}
        if etag:
            headers["If-None-Match"] = etag
        if modified:
            headers["If-Modified-Since"] = modified
        delay = 1.0
        for attempt in range(tries):
            try:
                r = self.http.get(url, headers=headers, timeout=timeout) if timeout else \
                    self.http.get(url, headers=headers)
            except httpx.HTTPError as exc:
                self._note(url, 0, str(exc)[:120])
                time.sleep(delay)
                delay *= 2
                continue
            if r.status_code == 304 and cached:
                self._note(url, 304, None)
                return cached
            if r.status_code == 200:
                body = r.text[: self.max_bytes]
                self._cache[url] = (r.headers.get("ETag"), r.headers.get("Last-Modified"), body)
                self._note(url, 200, None)
                return body
            if r.status_code in (429, 500, 502, 503, 504) and attempt < tries - 1:
                wait = float(r.headers.get("Retry-After") or delay)
                time.sleep(min(wait, 8.0))
                delay *= 2
                continue
            self._note(url, r.status_code, r.reason_phrase)
            return None
        return None

    def _note(self, url: str, status: int, error: str | None) -> None:
        host = urlparse(url).netloc
        rec = self.health.setdefault(host, {"host": host, "status": status, "error": error, "ok": status in (200, 304)})
        rec.update(status=status, error=error, ok=status in (200, 304),
                   checked_at=datetime.now(timezone.utc).isoformat())

    def close(self) -> None:
        self.http.close()


def rss_items(xml_text: str, limit: int = 60) -> list[dict]:
    """Standard RSS 2.0 and Atom, reduced to the fields we store."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        log.warning("feed parse failed: %s", exc)
        return []
    out: list[dict] = []
    for el in root.iter():
        tag = el.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        get = lambda name: (el.findtext(name) or "").strip()  # noqa: E731
        link = get("link") or get("guid")
        if not link:
            a = el.find("atom:link", NS)
            link = a.get("href") if a is not None else ""
        out.append({
            "title": strip_html(get("title")),
            "summary": strip_html(get("description") or get("summary") or el.findtext("content", default="")),
            "link": link.strip(),
            "published": parse_date(get("pubDate") or get("published") or get("updated")
                                    or el.findtext("dc:date", namespaces=NS)),
            "el": el,
        })
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- sources
FINANCE_TERMS = [
    "stock", "share", "equity", "market", "nifty", "sensex", "bse", "nse", "sebi", "rbi", "ipo",
    "listing", "demat", "broker", "brokerage", "trading", "trader", "intraday", "f&o", "futures",
    "options", "derivative", "expiry", "mutual fund", "sip", "nfo", "etf", "portfolio", "investor",
    "investment", "invest", "returns", "dividend", "bonus issue", "stock split", "buyback",
    "earnings", "results", "profit", "revenue", "margin", "valuation", "rupee", "inflation",
    "repo rate", "monetary policy", "mpc", "gdp", "fii", "dii", "bond", "yield", "gold", "silver",
    "commodity", "crude", "bank", "nbfc", "insurance", "tax", "itr", "gst", "budget", "epf", "nps",
    "ppf", "fd", "loan", "emi", "credit", "fintech", "sensexnext", "smallcap", "midcap", "largecap",
    "bluechip", "quarterly", "q1", "q2", "q3", "q4", "stake", "merger", "acquisition", "fundraise",
    "trade", "sector", "economy", "economic", "tariff", "treasury", "fund", "wealth", "savings",
    "pension", "currency", "forex", "dollar", "interest rate", "rate cut", "export", "import duty",
    "retirement", "saving", "money", "corpus", "asset", "debt", "capital", "finance", "financial",
    # Hindi and Hinglish, the way Indian finance creators actually title videos
    "bazaar", "bazar", "nivesh", "paisa", "paise", "munafa", "kamai", "kamaai", "byaj", "karz",
    "bachat", "mehngai", "sona", "chandi", "share bazar", "sharebazar", "nuksan", "daam", "rupaya",
]


def relevant(text: str, extra: list[str] | None = None) -> bool:
    """Is this about money at all?

    The news and creator channels we track publish plenty that is not: a markets channel
    runs a political interview, a finance creator posts a travel vlog. Without this the
    researcher clusters an impeachment vote under "the IPO queue".
    """
    return matches(text, FINANCE_TERMS + list(extra or []))


class RSSSource:
    """Several RSS feeds presented to the pipeline as one research platform."""

    item_type = "article"

    def __init__(self, platform: str, feeds: list[tuple[str, str]], fetcher: Fetcher,
                 per_feed: int = 25, require_keywords: bool = False, max_age_days: int = 3,
                 timeout: float | None = None, finance_only: bool = False):
        self.platform = platform
        self.timeout = timeout
        # A newspaper's markets feed still carries politics, sport and film. Without this the
        # agent cheerfully proposes a Reel about a summit photo-op.
        self.finance_only = finance_only
        self.feeds = feeds                  # (label, url)
        self.fetcher = fetcher
        self.per_feed = per_feed
        self.require_keywords = require_keywords
        self.max_age_days = max_age_days
        self.stats: dict[str, int] = {}

    def fetch_trending(self, keywords: list[str], limit: int = 80) -> list[SocialItem]:
        terms = list(keywords or []) + (FINANCE_TERMS if self.finance_only else [])
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.max_age_days)
        seen: set[str] = set()
        out: list[SocialItem] = []
        for label, url in self.feeds:
            body = self.fetcher.get(url, timeout=self.timeout)
            if not body:
                self.stats[label] = 0
                continue
            kept = 0
            for row in rss_items(body, limit=self.per_feed * 3):
                if not row["title"]:
                    continue
                when = row["published"]
                if when and when < cutoff:
                    continue
                blob = f"{row['title']} {row['summary']}"
                if (self.require_keywords or self.finance_only) and not matches(blob, terms):
                    continue
                key = canonical_url(row["link"]) or row["title"].lower()
                if key in seen:
                    continue
                seen.add(key)
                out.append(SocialItem(
                    platform=self.platform, external_id=item_id(self.platform, row["link"], row["title"]),
                    item_type=self.item_type, title=row["title"][:400], body_text=row["summary"][:1200],
                    url=row["link"] or None, author_handle=label, published_at=when,
                    metrics={"via": f"{self.platform}_rss", "source_name": label},
                ))
                kept += 1
                if kept >= self.per_feed:
                    break
            self.stats[label] = kept
        return out[:limit]


class ExchangeSource(RSSSource):
    """NSE archive RSS. The announcements feed carries well over a thousand filings a day,
    almost all of them from companies nobody makes content about, so it is keyword-filtered."""

    item_type = "filing"


class GoogleTrendsSource:
    """What India is searching for in the last few hours.

    The feed is national, so cricket and films dominate. Only finance-adjacent queries are
    kept, and a kept query is a supporting signal for a topic rather than a topic by itself.
    """

    platform = "google"
    URL = "https://trends.google.com/trending/rss?geo=IN"

    def __init__(self, fetcher: Fetcher, extra_terms: list[str] | None = None):
        self.fetcher = fetcher
        self.extra_terms = extra_terms or []
        self.seen_total = 0
        self.answered = False

    FINANCE = ["stock", "share", "market", "nifty", "sensex", "ipo", "bse", "nse", "sebi", "rbi", "rupee",
               "gold rate", "silver rate", "mutual fund", "sip", "demat", "trading", "invest", "budget",
               "gst", "income tax", "itr", "loan", "emi", "repo", "inflation", "bank", "crypto", "bitcoin",
               "dividend", "bonus issue", "stock split", "listing", "gmp", "f&o", "option", "fund", "fd rate",
               "salary", "pension", "epf", "nps", "insurance", "result", "q3", "q2", "earnings"]

    def fetch_trending(self, keywords: list[str], limit: int = 25) -> list[SocialItem]:
        self.answered = False
        body = self.fetcher.get(self.URL)
        if not body:
            return []
        self.answered = True
        terms = self.FINANCE + list(keywords or []) + self.extra_terms
        out: list[SocialItem] = []
        rows = rss_items(body, limit=60)
        self.seen_total = len(rows)
        for row in rows:
            title = row["title"]
            if not title or not matches(title, terms):
                continue
            el = row["el"]
            traffic = (el.findtext("ht:approx_traffic", namespaces=NS) or "").strip()
            news = []
            for n in el.findall("ht:news_item", NS):
                news.append({"title": strip_html(n.findtext("ht:news_item_title", namespaces=NS)),
                             "url": (n.findtext("ht:news_item_url", namespaces=NS) or "").strip(),
                             "source": (n.findtext("ht:news_item_source", namespaces=NS) or "").strip()})
            volume = int(re.sub(r"[^\d]", "", traffic) or 0)
            out.append(SocialItem(
                platform=self.platform, external_id=item_id("gt", title, title), item_type="search_query",
                title=title[:200],
                body_text=" | ".join(n["title"] for n in news if n["title"])[:800],
                url=news[0]["url"] if news and news[0]["url"] else None,
                author_handle="Google Trends India", published_at=row["published"],
                metrics={"search_volume": volume or None, "via": "google_trends_rss",
                         "news_count": len(news)} if volume else {"via": "google_trends_rss",
                                                                   "news_count": len(news)},
            ))
            if len(out) >= limit:
                break
        return out


class GoogleNewsSource:
    """Keyword sweep across Indian news.

    Off unless GOOGLE_NEWS_ENABLED is set. Google News' own feed terms describe it as a
    personal, non-commercial feed; for a broker that is a decision for Finvasia's legal
    team, not for this code. Publisher RSS covers most of the same ground without the
    question, so the default is off.
    """

    platform = "google_news"
    BASE = "https://news.google.com/rss/search"

    def __init__(self, fetcher: Fetcher, enabled: bool = False, languages: tuple[str, ...] = ("en", "hi")):
        self.fetcher = fetcher
        self.enabled = enabled
        self.languages = languages

    def fetch_trending(self, keywords: list[str], limit: int = 40) -> list[SocialItem]:
        if not self.enabled:
            return []
        out: list[SocialItem] = []
        for kw in (keywords or [])[:4]:
            for lang in self.languages:
                ceid = f"IN:{lang}"
                url = (f"{self.BASE}?q={quote_plus(kw + ' when:1d')}&hl={lang}-IN"
                       f"&gl=IN&ceid={quote_plus(ceid)}")
                body = self.fetcher.get(url)
                if not body:
                    continue
                for row in rss_items(body, limit=12):
                    if not row["title"]:
                        continue
                    out.append(SocialItem(
                        platform=self.platform, external_id=item_id("gn", row["link"], row["title"]),
                        item_type="article", title=row["title"][:400], body_text=row["summary"][:600],
                        url=row["link"] or None, author_handle=f"Google News ({lang})",
                        published_at=row["published"],
                        metrics={"via": "google_news_rss", "query": kw},
                    ))
                if len(out) >= limit:
                    return out[:limit]
        return out[:limit]


class WikipediaDemandSource:
    """Daily pageviews for evergreen finance articles: a free, legal interest signal.

    A jump in views of "Systematic investment plan" is real audience demand for an
    explainer, and it does not decay the way a news story does.
    """

    platform = "wikipedia"
    BASE = "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article"
    ARTICLES = ["Systematic_investment_plan", "Mutual_fund", "Initial_public_offering", "Demat_account",
                "Option_(finance)", "NIFTY_50", "BSE_SENSEX", "Securities_and_Exchange_Board_of_India",
                "Income_tax_in_India", "Public_Provident_Fund_(India)", "Employees'_Provident_Fund_Organisation",
                "Exchange-traded_fund", "Futures_contract", "Short_selling", "Dividend", "Stock_split",
                "Candlestick_chart", "Technical_analysis", "Bond_(finance)", "National_Pension_System"]

    def __init__(self, fetcher: Fetcher, articles: list[str] | None = None, days: int = 30):
        self.fetcher = fetcher
        self.articles = articles or self.ARTICLES
        self.days = days

    def fetch_trending(self, keywords: list[str], limit: int = 20) -> list[SocialItem]:
        end = date.today() - timedelta(days=1)
        start = end - timedelta(days=self.days)
        out: list[SocialItem] = []
        for article in self.articles[:limit]:
            url = (f"{self.BASE}/en.wikipedia.org/all-access/user/{quote_plus(article)}/daily/"
                   f"{start:%Y%m%d}/{end:%Y%m%d}")
            body = self.fetcher.get(url)
            if not body:
                continue
            try:
                import json

                series = [int(p.get("views") or 0) for p in json.loads(body).get("items", [])]
            except (ValueError, TypeError):
                continue
            if len(series) < 8:
                continue
            recent = sum(series[-3:]) / 3
            baseline = sum(series[:-3]) / max(len(series) - 3, 1)
            ratio = recent / baseline if baseline else 1.0
            if ratio < 1.25:                       # only surface genuine jumps
                continue
            name = article.replace("_", " ")
            out.append(SocialItem(
                platform=self.platform, external_id=item_id("wiki", article, article), item_type="search_query",
                title=f"{name}: searches up {round((ratio - 1) * 100)}%",
                body_text=(f"Wikipedia readers of '{name}' rose from about {round(baseline)} to {round(recent)} "
                           f"views a day over {self.days} days."),
                url=f"https://en.wikipedia.org/wiki/{article}",
                author_handle="Wikipedia pageviews", published_at=datetime.now(timezone.utc),
                metrics={"search_volume": round(recent), "baseline": round(baseline),
                         "ratio": round(ratio, 2), "via": "wikimedia_pageviews"},
            ))
        return out


# --------------------------------------------------------------------------- catalogue
NSE = "https://nsearchives.nseindia.com/content/RSS"

# Measured from the Render instance (Singapore) on 16 Dec 2026: every NSE archive feed hangs
# until the socket times out, and Moneycontrol and Business Standard answer 403. The same URLs
# return normally from an Indian residential address, so this is IP-based blocking, not a bad
# URL. They stay here, off by default, so the team can switch them on if the service ever runs
# from an Indian address -- /sources/test re-checks them either way.
BLOCKED_FROM_CLOUD = [
    ("NSE circulars", f"{NSE}/Circulars.xml"),
    ("NSE financial results", f"{NSE}/Financial_Results.xml"),
    ("NSE board meetings", f"{NSE}/Board_Meetings.xml"),
    ("NSE corporate actions", f"{NSE}/Corporate_action.xml"),
    ("NSE announcements", f"{NSE}/Online_announcements.xml"),
    ("Moneycontrol buzzing stocks", "https://www.moneycontrol.com/rss/buzzingstocks.xml"),
    ("Moneycontrol business", "https://www.moneycontrol.com/rss/business.xml"),
    ("Business Standard markets", "https://www.business-standard.com/rss/markets-106.rss"),
]

EXCHANGE_FEEDS: list[tuple[str, str]] = []

REGULATOR_FEEDS = [
    ("SEBI", "https://www.sebi.gov.in/sebirss.xml"),
    ("RBI press releases", "https://www.rbi.org.in/pressreleases_rss.xml"),
]

NEWS_FEEDS = [
    ("Economic Times Markets", "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"),
    ("Economic Times Stocks", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
    ("Livemint Markets", "https://www.livemint.com/rss/markets"),
    ("Livemint Money", "https://www.livemint.com/rss/money"),
]


def build_sources(settings, brand, fetcher: Fetcher | None = None) -> tuple[list, Fetcher]:
    """Every keyless research source, in the order the pipeline should read them."""
    f = fetcher or Fetcher()
    seeds = list(brand.keywords.get("seeds", []))
    extra = list(EXCHANGE_FEEDS)
    if getattr(settings, "exchange_feeds_enabled", False):
        extra += BLOCKED_FROM_CLOUD
    sources = [
        RSSSource("news", NEWS_FEEDS, f, per_feed=20, max_age_days=2, finance_only=True),
        RSSSource("regulator", REGULATOR_FEEDS, f, per_feed=12, max_age_days=14),
        GoogleTrendsSource(f, extra_terms=seeds),
        WikipediaDemandSource(f),
        GoogleNewsSource(f, enabled=bool(getattr(settings, "google_news_enabled", False))),
    ]
    if extra:
        sources.insert(1, ExchangeSource("exchange", extra, f, per_feed=15, max_age_days=3, timeout=35.0))
    return sources, f


def probe(settings, brand) -> list[dict]:
    """Fetch every configured feed once and report what came back.

    Run this from the server after a deploy: a feed that works from a laptop can be refused
    from a datacentre address, and a silent feed must never be mistaken for a quiet news day.
    No model is called, so it costs nothing.
    """
    f = Fetcher(timeout=8.0)
    checks: list[tuple[str, str, str]] = [(p, label, url) for p, feeds in
                                          (("news", NEWS_FEEDS), ("exchange", EXCHANGE_FEEDS),
                                           ("regulator", REGULATOR_FEEDS))
                                          for label, url in feeds]
    checks += [("blocked", label, url) for label, url in BLOCKED_FROM_CLOUD]
    checks.append(("google", "Google Trends India", GoogleTrendsSource.URL))
    checks.append(("wikipedia", "Wikimedia pageviews",
                   f"{WikipediaDemandSource.BASE}/en.wikipedia.org/all-access/user/"
                   f"Mutual_fund/daily/{(date.today() - timedelta(days=5)):%Y%m%d}/"
                   f"{(date.today() - timedelta(days=1)):%Y%m%d}"))
    if getattr(settings, "google_news_enabled", False):
        checks.append(("google_news", "Google News (en-IN)",
                       f"{GoogleNewsSource.BASE}?q=nifty+when:1d&hl=en-IN&gl=IN&ceid=IN%3Aen"))
    out = []
    now = datetime.now(timezone.utc)
    for platform, label, url in checks:
        # The known-blocked ones get a short timeout: the point is to show they are still
        # refused from here, not to wait half a minute proving it again.
        body = f.get(url, tries=1, timeout=6.0 if platform == "blocked" else None)
        host = urlparse(url).netloc
        health = f.health.get(host, {})
        row = {"platform": platform, "name": label, "host": host,
               "status": health.get("status"), "ok": False, "items": 0,
               "newest_age_h": None, "error": health.get("error")}
        if body:
            if url.startswith(WikipediaDemandSource.BASE):
                try:
                    import json

                    items = json.loads(body).get("items", [])
                    row.update(ok=bool(items), items=len(items))
                except ValueError as exc:
                    row["error"] = str(exc)[:120]
            else:
                rows = rss_items(body, limit=80)
                newest = max((r["published"] for r in rows if r["published"]), default=None)
                row.update(ok=bool(rows), items=len(rows),
                           newest_age_h=round((now - newest).total_seconds() / 3600, 1) if newest else None)
            if not row["ok"] and not row["error"]:
                row["error"] = "answered, but no items could be parsed"
        if platform == "blocked" and not row["ok"]:
            row["error"] = "blocked for this server's address (works from an Indian connection)"
        out.append(row)
    f.close()
    return out
