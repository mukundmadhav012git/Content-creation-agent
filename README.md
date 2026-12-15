# Shoonya AI Social Media Management Agent

End-to-end content automation for Shoonya: research what the audience cares about, study competitors,
write compliant scripts, generate and edit short videos, get a human approval, publish, and learn from results.

Everything runs today in **mock mode** (no accounts needed): sample research data, a placeholder avatar,
real FFmpeg rendering, mock publishing. Each integration switches to live as soon as its keys are added.

## How it fits together

```
EventBridge / scheduler
  ├─ research (every 2h)   Researcher + Competitor agents ──► ranked topics (Research DB)
  ├─ plan (daily 08:00)    Orchestrator picks topics by score and pillar mix ──► starts content jobs
  │                         Content job (LangGraph):
  │                           Script & Hooks ─► Compliance check ─► Video Generator ─► Video Editor
  │                           ─► Approval Desk (Slack) ── pauses until a human decides ──┐
  │                              reject: Feedback Fixer routes back to script or video ◄──┤
  │                              approve: Scheduler books slots ◄────────────────────────┘
  ├─ publish-due (15 min)  Auto Uploader publishes booked posts
  └─ analytics (hourly)    Analytics Loop ─► hook scores + ranking weights (feeds the next research run)
```

Nothing is ever published without a human approval. Every video carries an "AI-generated" label and the
market-risk disclaimer for its whole length. See [docs/AGENT_MAP.md](docs/AGENT_MAP.md) for where each of the
31 agents in the architecture diagram lives in the code.

## Run it locally (5 minutes, no keys)

```bash
pip install -e ".[dev]"          # Python 3.11+, needs ffmpeg on PATH
cp .env.example .env
shoonya-agent demo               # research → plan → reject → revise → approve → publish → analytics
pytest -q                        # 12 tests, full pipeline included
```

The demo prints the ranked topics and the path of the rendered video and thumbnail in `data/media/`.

Run the API and review jobs yourself:

```bash
shoonya-agent serve                                   # http://localhost:8000/docs
curl -X POST localhost:8000/cycles/research
curl -X POST "localhost:8000/cycles/plan?limit=1"
curl localhost:8000/content-jobs                      # find the job waiting for approval
curl -X POST localhost:8000/content-jobs/<id>/decision \
     -H 'content-type: application/json' -d '{"decision":"approve","reviewer":"me"}'
```

Or the full stack with Postgres and the scheduler: `docker compose up --build`.

## Free live demo (mock mode)

`render.yaml` deploys the mock version to Render's free tier straight from this repo: one web service that
serves the reviewer dashboard at `/`, the API at `/docs`, and runs every agent cycle on a timer inside the same
process. Open the dashboard, enter the generated `API_KEY` (Render → service → Environment), then
"Run research" → "Plan 1 job" → watch the video → Approve or send it back.
The free instance sleeps when idle and resets its data on restart; point `DATABASE_URL` and
`CHECKPOINT_DATABASE_URL` at a free Postgres (e.g. Neon) to keep jobs and history.

## Configure for the brand

All brand knowledge lives in [`config/brand/shoonya.yaml`](config/brand/shoonya.yaml): voice, pillars and
their target mix, approved product claims, competitors, banned phrases, disclaimers, CTAs, avatar persona,
posting windows and caps, blackout dates. Items marked `TODO(team)` come from the marketing, product and
compliance documents. Running the same agents for another brand means writing another YAML file.

## Go live, step by step

Follow [docs/ACCOUNTS_SETUP.md](docs/ACCOUNTS_SETUP.md). In short:

| Step | Unlocks |
|---|---|
| Anthropic API key | Real research summaries, topics, hooks, scripts and compliance review |
| YouTube Data API key | Live research and YouTube competitor tracking |
| Slack app | Approval cards with Approve / Fix script / Fix video / Compliance buttons |
| Meta app (after App Review) + S3 bucket | Instagram research, competitors and Reels publishing; Facebook Reels |
| YouTube OAuth for the brand channel | Shorts upload |
| Avatar vendor (after testing Hindi/Hinglish) | Real presenter, voice and lip sync (implement `VendorAvatar`) |

Not built yet, by design: posting to X and LinkedIn, Google Trends data, Reddit (needs Reddit's commercial approval).
TikTok is excluded because it is banned in India.

## Deploy to AWS

[`infra/terraform`](infra/terraform) creates: VPC, ALB, ECS Fargate API service, EventBridge Scheduler running
each agent cycle as an ECS task, RDS Postgres (data + LangGraph checkpoints so paused jobs survive restarts),
S3 for media, Secrets Manager for keys, CloudWatch logs.

```bash
cd infra/terraform
terraform init && terraform apply                     # first deploy: force_mock=true, app_env=staging
aws ecr get-login-password | docker login --username AWS --password-stdin <ecr_repository_url>
docker build -t <ecr_repository_url>:latest ../.. && docker push <ecr_repository_url>:latest
aws ecs update-service --cluster <ecs_cluster> --service <ecs_service> --force-new-deployment
```

Then fill the keys in the `<project>-<env>/app` secret in Secrets Manager, set `force_mock=false`,
`terraform apply` again, and redeploy. GitHub Actions (`.github/workflows`) run tests on every PR and
deploy on merge to `main` once the repository variables listed in `deploy.yml` are set.
Add an ACM certificate (`certificate_arn`) before connecting Slack: interactivity needs HTTPS.

## Project layout

```
config/brand/shoonya.yaml   brand context shared by all agents
src/shoonya_agent/
  agents/                   research, competitor, script, video, approval, analytics, orchestrator
  integrations/             YouTube, Meta, X, Reddit, Slack, S3, avatar vendors + mocks
  pipeline.py               LangGraph content graph and the scheduled cycles
  api.py  cli.py            HTTP API (reviewers, Slack) and commands for scheduled tasks
db/research_schema_full.sql full analytical Research DB design (pgvector) for scaling up
infra/terraform/            AWS deployment
tests/                      unit + end-to-end tests
```
