# Where each agent from the architecture diagram lives

Agents that need judgement call the LLM; the rest are plain code (cheaper, faster, testable).
Every run of every agent is logged in the `agent_runs` table (status, output count, tokens, errors).

| # | Diagram agent | Code | Type |
|---|---|---|---|
| — | AI Orchestrator | `agents/orchestrator.py` `plan_day` + `pipeline.py` | code + workflow |
| — | Context & Memory / Business Info / Your Voice | `config/brand/shoonya.yaml`, `brand.py` `system_context` | config |
| 1 | Trend Spotter | `agents/research.py` `collect` + `integrations/*` | code |
| 2 | Reddit Miner | `integrations/other_platforms.py` `RedditResearchClient` | code |
| 3 | YouTube Scout | `integrations/youtube.py` `YouTubeClient.fetch_trending` | code |
| 4 | Keyword Finder | `collect` (seed + campaign keywords), trend `keywords` in evidence | code |
| 5 | Topic Ranker | `agents/research.py` `analyze_trends` + `rank_topics` | LLM + scoring |
| 6 | Profile Tracker | `agents/competitor.py` `track` | code |
| 7 | 24h Video Watcher | `CompetitorSource.fetch_recent` (YouTube, Instagram) | code |
| 8 | View Counter | `agents/competitor.py` `track` (views, engagement, followers) | code |
| 9 | Viral Picker | `agents/competitor.py` `score_virality` (vs the account's own median) | code |
| 10 | Format Decoder | `agents/competitor.py` `decode_formats` | LLM |
| 11 | Style Learner | `agents/script.py` `style_examples` | code |
| 12 | Script Writer | `agents/script.py` `write_script` | LLM |
| 13 | Hook Generator | `agents/script.py` `generate_hooks` | LLM |
| 14 | Hook Scorer | `agents/script.py` `score_hooks` | heuristics + LLM |
| 15 | Fact Checker | `agents/script.py` `compliance_check` (rules + independent LLM review) | rules + LLM |
| 16–17, 20 | AI Avatar, Voice Clone, Lip Sync | `integrations/avatar.py` (one vendor call) | vendor API |
| 18 | Scene Builder | `agents/video.py` caption timing per section | code |
| 19 | B-Roll Finder | `agents/video.py` `find_broll` (licensed clips in `assets/broll`) | code |
| 21 | Cut Agent | `agents/video.py` `edit` | FFmpeg |
| 22 | Caption Agent | `agents/video.py` `edit` (timed captions, AI label, disclaimer) | FFmpeg |
| 23 | Motion Agent | `agents/video.py` `edit` (end card; extend with templates) | FFmpeg |
| 24 | Sound Agent | vendor voice track; add licensed music in `edit` | FFmpeg |
| 25 | Thumbnail Agent | `agents/video.py` `make_thumbnail` | Pillow |
| 26 | Approval Desk | `agents/approval.py` `request_approval`, `integrations/slack.py` | Slack |
| 27 | Feedback Fixer | `agents/approval.py` `plan_revision` | rules + LLM |
| 28 | Scheduler | `agents/approval.py` `schedule` | code |
| 29 | Auto Uploader | `agents/approval.py` `publish_due` | platform APIs |
| 30 | Analytics Loop | `agents/analytics.py` `collect` + `learn` | code |

## Content job states

`created → scripting → (compliance retry ≤2) → video → editing → awaiting_approval →`
`approved → scheduled → published`, or `revising` (back to script or video, max 3 revisions),
`compliance_failed`, `rejected`, `failed`.
