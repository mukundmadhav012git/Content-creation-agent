# Shoonya Content Agent — how it runs

## What the agents read

| Source | Key needed | What it gives | Look-back |
|---|---|---|---|
| YouTube Data API v3 | `YOUTUBE_API_KEY` | competitor videos, views/likes/comments, keyword search, **viewer comments** | 30 days for channel medians, 7 days for research |
| YouTube channel RSS | none | the same videos minus comments, used if the key is missing | 7 days |
| SEBI + RBI RSS | none | rule changes and press releases | 14 days |
| Publisher RSS (Economic Times ×2, Livemint ×2) | none | what the market is reacting to | 2 days |
| Google Trends RSS (geo=IN) | none | what India is searching for, filtered to finance | hourly feed |
| Wikimedia pageviews | none | slow-moving demand for evergreen topics | 30 days vs baseline |
| Google News RSS | none | broad keyword sweep — **off by default** | 1 day |

**Not used, and why.** Reddit's anonymous JSON stopped answering in May 2026, its RSS ended in
November 2026, and the remaining public API closes in March 2027; a broker's marketing is
commercial use in any case. Quora has no API. X is pay-per-use. Instagram and Threads need an
approved Meta app. Google News is implemented but switched off, because its feed terms describe
personal, non-commercial use — turn on `GOOGLE_NEWS_ENABLED` only after Finvasia's legal view.

**Blocked from this server, measured not assumed.** Probed from the Render instance in Singapore
on 16 Dec 2026: all five NSE archive feeds hang until the socket times out, and Moneycontrol and
Business Standard answer `403 Forbidden` — with a browser user-agent and a 35-second timeout. The
same URLs load normally from an Indian residential connection, so this is address-based blocking.
They are kept in the code behind `EXCHANGE_FEEDS_ENABLED=false` and are still probed by
`/sources/test`, which labels them "blocked for this server's address". Switch them on only if the
service is ever moved to an Indian connection. No attempt is made to work around the block, and
NSE's `/api/` JSON is never called: it is disallowed in their robots.txt.

**What this costs.** No live filings, results calendars or board-meeting notices. Those stories
still arrive through ET and Livemint, a few hours later and already written up.

## Time awareness

`freshness.py` decides whether information may be presented as current. Nothing about this is
left to the model.

- **Sessions** come from an IST trading calendar: weekends, the NSE holiday list, and the
  09:15–15:30 session. Before the open, "the market" means yesterday's session.
- **Event time, not publication time.** An article published an hour ago about last week's crash
  is dated to last week. Phrases like "4 din pehle", "last week" and explicit dates are read.
- **Categories** carry their own limits: a session move dies with its session, news lasts 48 h,
  regulatory explainers 14 days, education never expires.
- **Scripts are checked twice** — when written, and again before publishing. A script that says
  "aaj" must have a source from the current reference session, and every figure in it must appear
  in one of its sources. If not, it is held for a person; approving anyway is allowed and recorded
  against the reviewer's name.

### Holidays
Paste the official NSE list into `config/brand/shoonya.yaml` each year:

```yaml
market_calendar:
  holidays: ["2027-01-26", "2027-03-02", ...]
```

A year with no list is reported as unverified, and time-sensitive scripts carry that warning
rather than guessing.

## Models and cost

| Job | Model | Why |
|---|---|---|
| Naming clusters, labelling formats, grouping questions | Gemini 3.5 Flash Lite | high volume, mechanical, ~2 s a call |
| Writing scripts | Claude, falling back to Gemini | people read the output |
| Everything, if both are unreachable | rule-based fallback | the run still finishes |

Guards: `DAILY_TOKEN_BUDGET` (default 150,000) stops the costly buttons for the day;
`llm.usage()` is shown on the Data sources tab; per-run caps keep one research run to a handful
of calls.

## Environment variables

| Name | Needed | Note |
|---|---|---|
| `API_KEY` | yes | the dashboard access link uses it |
| `GEMINI_API_KEY` | strongly | without it everything falls back to Claude |
| `ANTHROPIC_API_KEY` | optional | script quality |
| `YOUTUBE_API_KEY` | strongly | comments and search need it |
| `DATABASE_URL` | **see below** | |
| `RESEARCH_FEEDS_ENABLED` | default on | the keyless RSS sources |
| `YOUTUBE_COMMENTS_ENABLED` | default on | audience questions |
| `GOOGLE_NEWS_ENABLED` | default off | legal decision first |
| `MARKET_HOLIDAYS` | optional | overrides the brand config list |

### The one real infrastructure gap
On Render's free plan the SQLite file is wiped on every deploy and when the instance sleeps.
Metric snapshots therefore never accumulate, so **velocity falls back to views÷age and is marked
`estimated`** on the dashboard. Point `DATABASE_URL` at any managed Postgres and real velocity,
acceleration and lifecycle detection start working. Nothing else needs to change.

## Running it

```
POST /cycles/research     collect, score, rank              (a few model calls)
POST /sources/test        probe every feed from the server  (free, no model calls)
GET  /today               the marketing team's first screen
GET  /sources             feed health + model spend
POST /topics/{id}/script  write a script
POST /content-jobs        make the video and ask for approval
POST /content-jobs/{id}/revalidate   re-check a script against current research
POST /cycles/publish-due  revalidate, then publish what is due
```

Suggested times (IST, weekdays): 07:30 pre-market, 12:30 midday, 16:00 post-close, 20:30 planning.
The in-process scheduler is off because the free instance sleeps; drive it from an external cron
hitting `/cycles/research` with the `X-API-Key` header.

## Safety

- Fetched text is sanitised before it reaches any prompt, and an item containing injection
  patterns is dropped at collection with a log line.
- Two compliance layers: the brand's banned phrases, and a SEBI gate covering promised returns,
  tips, target prices and trade levels. A model may make a verdict stricter, never looser.
- Every script must carry the educational disclaimer and the AI label the 2026 IT Rules require.
- Approving a video twice does not book a second set of slots.
