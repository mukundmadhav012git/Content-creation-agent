-- =====================================================================
-- Shoonya AI Social Media Management Agent
-- Research Database (used by the Research and Competitor agent groups)
-- Target: PostgreSQL 15+ with the pgvector extension
-- =====================================================================
-- Layers
--   1. Reference   : inputs from the Shoonya team (pillars, campaigns, keyword lists, restricted sources)
--   2. Raw         : everything collectors pull every 15 minutes
--   3. Enriched    : LLM tags, summaries, embeddings, compliance flags per raw item
--   4. Core        : trends, keywords, audience questions, hooks, videos
--   5. Decision    : ranked topic candidates with score breakdown and evidence
--   6. Feedback    : performance of published content, scoring weights, agent run log
-- =====================================================================

CREATE SCHEMA IF NOT EXISTS research;
SET search_path TO research, public;

CREATE EXTENSION IF NOT EXISTS vector;     -- pgvector, for similarity search and trend clustering
CREATE EXTENSION IF NOT EXISTS pg_trgm;    -- fuzzy text matching for de-duplicating questions and hooks

-- ---------------------------------------------------------------------
-- 1. REFERENCE (provided or approved by the Shoonya team)
-- ---------------------------------------------------------------------

CREATE TABLE content_pillars (
    pillar_id        SERIAL PRIMARY KEY,
    name             TEXT NOT NULL UNIQUE,            -- e.g. Education, Market updates, Product demos
    description      TEXT,
    target_share_pct NUMERIC(5,2),                    -- planned share of total content, e.g. 40.00
    is_active        BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE niches (
    niche_id   SERIAL PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE,                  -- e.g. F&O basics, IPOs, taxation, budget, mutual funds
    pillar_id  INT REFERENCES content_pillars(pillar_id),
    parent_id  INT REFERENCES niches(niche_id),       -- optional hierarchy
    is_active  BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE campaigns (                              -- marketing calendar and campaign priorities
    campaign_id  SERIAL PRIMARY KEY,
    name         TEXT NOT NULL,
    description  TEXT,
    pillar_id    INT REFERENCES content_pillars(pillar_id),
    start_date   DATE NOT NULL,
    end_date     DATE NOT NULL,
    priority     SMALLINT NOT NULL DEFAULT 3 CHECK (priority BETWEEN 1 AND 5),  -- 5 = highest
    keywords     TEXT[],
    CHECK (end_date >= start_date)
);

CREATE TABLE keyword_rules (                          -- branded and banned keywords from the team
    rule_id    SERIAL PRIMARY KEY,
    term       TEXT NOT NULL,
    rule_type  TEXT NOT NULL CHECK (rule_type IN ('branded','campaign','banned')),
    note       TEXT,
    UNIQUE (term, rule_type)
);

CREATE TABLE sources (                                -- every channel, subreddit, site or account the agents read
    source_id     SERIAL PRIMARY KEY,
    platform      TEXT NOT NULL CHECK (platform IN
                  ('instagram','youtube','tiktok','x','reddit','linkedin','google','news','other')),
    handle        TEXT NOT NULL,                      -- subreddit, channel id, account handle, domain
    source_type   TEXT NOT NULL DEFAULT 'discovered'
                  CHECK (source_type IN ('discovered','competitor','own','restricted')),
    quality_score NUMERIC(4,3),                       -- learned over time from usefulness of its items
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,
    added_by      TEXT NOT NULL DEFAULT 'agent',      -- agent name or 'team'
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (platform, handle)
);

-- ---------------------------------------------------------------------
-- 6a. AGENT RUN LOG (created early because other tables reference it)
-- ---------------------------------------------------------------------

CREATE TABLE agent_runs (
    run_id         BIGSERIAL PRIMARY KEY,
    agent_name     TEXT NOT NULL,                     -- Trend Spotter, Reddit Miner, Topic Ranker ...
    started_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at    TIMESTAMPTZ,
    status         TEXT NOT NULL DEFAULT 'running'
                   CHECK (status IN ('running','success','partial','failed')),
    items_read     INT DEFAULT 0,
    items_written  INT DEFAULT 0,
    llm_tokens     INT DEFAULT 0,
    error_message  TEXT,
    params         JSONB
);
CREATE INDEX ix_agent_runs_agent_time ON agent_runs (agent_name, started_at DESC);

-- ---------------------------------------------------------------------
-- 2. RAW (landing layer, written every 15 minutes by collectors)
-- ---------------------------------------------------------------------

CREATE TABLE raw_items (
    item_id        BIGSERIAL PRIMARY KEY,
    source_id      INT NOT NULL REFERENCES sources(source_id),
    platform       TEXT NOT NULL,
    external_id    TEXT NOT NULL,                     -- post id, video id, thread id, query+date for Google
    item_type      TEXT NOT NULL CHECK (item_type IN
                   ('post','reel','short','video','thread','comment','search_query','article')),
    url            TEXT,
    title          TEXT,
    body_text      TEXT,                              -- caption, thread text, transcript excerpt
    author_handle  TEXT,                              -- public handle only; no other personal data
    language       TEXT,                              -- en, hi, hinglish
    published_at   TIMESTAMPTZ,
    first_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    raw_payload_s3 TEXT,                              -- full API response kept in S3, path stored here
    run_id         BIGINT REFERENCES agent_runs(run_id),
    UNIQUE (platform, external_id)
);
CREATE INDEX ix_raw_items_published ON raw_items (published_at DESC);
CREATE INDEX ix_raw_items_source    ON raw_items (source_id);

CREATE TABLE item_metrics_snapshots (                 -- time series, so growth (velocity) can be measured
    item_id          BIGINT NOT NULL REFERENCES raw_items(item_id) ON DELETE CASCADE,
    captured_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    views            BIGINT,
    likes            BIGINT,
    comments         BIGINT,
    shares           BIGINT,
    saves            BIGINT,
    upvotes          BIGINT,                          -- Reddit
    search_volume    BIGINT,                          -- Google / keyword data
    author_followers BIGINT,                          -- for follower-adjusted virality
    PRIMARY KEY (item_id, captured_at)
);

-- ---------------------------------------------------------------------
-- 3. ENRICHED (one row per raw item, written by the enrichment step)
-- ---------------------------------------------------------------------

CREATE TABLE item_enrichment (
    item_id           BIGINT PRIMARY KEY REFERENCES raw_items(item_id) ON DELETE CASCADE,
    summary           TEXT,
    niche_ids         INT[],                          -- matched niches
    pillar_id         INT REFERENCES content_pillars(pillar_id),
    entities          JSONB,                          -- stocks, indices, events, products mentioned
    sentiment         NUMERIC(4,3),                   -- -1 to 1
    format_label      TEXT,                           -- explainer, myth-buster, news reaction ...
    is_relevant       BOOLEAN NOT NULL DEFAULT TRUE,  -- false = off-topic for Shoonya
    compliance_flags  TEXT[],                         -- e.g. stock_tip, guaranteed_returns, political
    embedding         vector(1536),                   -- set dimension to match the embedding model used
    model_version     TEXT,
    enriched_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_enrichment_embedding ON item_enrichment USING hnsw (embedding vector_cosine_ops);
CREATE INDEX ix_enrichment_niches    ON item_enrichment USING gin (niche_ids);

-- ---------------------------------------------------------------------
-- 4. CORE ENTITIES
-- ---------------------------------------------------------------------

CREATE TABLE trends (                                 -- a cluster of related items about one subject
    trend_id       BIGSERIAL PRIMARY KEY,
    name           TEXT NOT NULL,
    description    TEXT,
    niche_id       INT REFERENCES niches(niche_id),
    status         TEXT NOT NULL DEFAULT 'emerging'
                   CHECK (status IN ('emerging','rising','peaking','fading','expired')),
    first_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    centroid       vector(1536),                      -- average embedding of member items
    compliance_risk TEXT NOT NULL DEFAULT 'low' CHECK (compliance_risk IN ('low','review','blocked'))
);
CREATE INDEX ix_trends_status ON trends (status, last_seen_at DESC);

CREATE TABLE trend_items (
    trend_id   BIGINT NOT NULL REFERENCES trends(trend_id) ON DELETE CASCADE,
    item_id    BIGINT NOT NULL REFERENCES raw_items(item_id) ON DELETE CASCADE,
    similarity NUMERIC(4,3),
    PRIMARY KEY (trend_id, item_id)
);

CREATE TABLE trend_snapshots (                        -- trend momentum every 15 minutes
    trend_id         BIGINT NOT NULL REFERENCES trends(trend_id) ON DELETE CASCADE,
    captured_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    item_count       INT NOT NULL,
    platform_count   SMALLINT NOT NULL,               -- trend on several platforms = stronger signal
    total_engagement BIGINT,
    velocity         NUMERIC,                         -- growth rate versus previous window
    PRIMARY KEY (trend_id, captured_at)
);

CREATE TABLE keywords (                               -- discovered by Keyword Finder
    keyword_id     BIGSERIAL PRIMARY KEY,
    term           TEXT NOT NULL UNIQUE,
    language       TEXT,
    niche_id       INT REFERENCES niches(niche_id),
    search_volume  BIGINT,
    trend_score    NUMERIC,                           -- recent growth in interest
    competition    NUMERIC,                           -- how saturated the keyword is
    is_banned      BOOLEAN NOT NULL DEFAULT FALSE,    -- copied from keyword_rules
    first_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE audience_questions (                     -- real questions people ask (Reddit, comments, Google)
    question_id    BIGSERIAL PRIMARY KEY,
    question_text  TEXT NOT NULL,
    niche_id       INT REFERENCES niches(niche_id),
    frequency      INT NOT NULL DEFAULT 1,            -- how many times seen (after de-duplication)
    first_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    answered       BOOLEAN NOT NULL DEFAULT FALSE,    -- true once Shoonya has published content on it
    embedding      vector(1536)
);
CREATE INDEX ix_questions_trgm ON audience_questions USING gin (question_text gin_trgm_ops);

CREATE TABLE question_items (
    question_id BIGINT NOT NULL REFERENCES audience_questions(question_id) ON DELETE CASCADE,
    item_id     BIGINT NOT NULL REFERENCES raw_items(item_id) ON DELETE CASCADE,
    PRIMARY KEY (question_id, item_id)
);

CREATE TABLE videos (                                 -- own and competitor videos (shared with Competitor group)
    video_id          BIGSERIAL PRIMARY KEY,
    item_id           BIGINT UNIQUE REFERENCES raw_items(item_id),
    source_id         INT NOT NULL REFERENCES sources(source_id),
    owner_type        TEXT NOT NULL CHECK (owner_type IN ('own','competitor','other')),
    duration_sec      INT,
    format_label      TEXT,
    transcript        TEXT,
    hook_text         TEXT,                           -- first 3 seconds, extracted
    views_24h         BIGINT,
    followers_at_post BIGINT,
    viral_score       NUMERIC,                        -- views relative to follower count and account baseline
    is_viral          BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE hooks (                                  -- hook library, built by agents
    hook_id        BIGSERIAL PRIMARY KEY,
    hook_text      TEXT NOT NULL,
    origin         TEXT NOT NULL CHECK (origin IN ('competitor','own','generated')),
    video_id       BIGINT REFERENCES videos(video_id),
    niche_id       INT REFERENCES niches(niche_id),
    pattern        TEXT,                              -- question, shock stat, myth, mistake, story ...
    language       TEXT,
    score          NUMERIC,                           -- set by Hook Scorer, tuned by Analytics Loop
    times_used     INT NOT NULL DEFAULT 0,
    is_approved    BOOLEAN NOT NULL DEFAULT FALSE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_hooks_trgm ON hooks USING gin (hook_text gin_trgm_ops);

-- ---------------------------------------------------------------------
-- 5. DECISION (Topic Ranker output, read by the Orchestrator)
-- ---------------------------------------------------------------------

CREATE TABLE scoring_weights (                        -- versioned, so every ranking can be explained later
    weights_version   SERIAL PRIMARY KEY,
    w_velocity        NUMERIC NOT NULL,
    w_audience_fit    NUMERIC NOT NULL,
    w_strategy_fit    NUMERIC NOT NULL,               -- pillar mix gap and campaign priority
    w_competitor_proof NUMERIC NOT NULL,
    w_question_demand NUMERIC NOT NULL,
    w_freshness       NUMERIC NOT NULL,               -- penalise topics already covered recently
    risk_penalty      NUMERIC NOT NULL,
    created_by        TEXT NOT NULL DEFAULT 'analytics_loop',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    is_active         BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE UNIQUE INDEX ux_one_active_weights ON scoring_weights (is_active) WHERE is_active;

CREATE TABLE topics (
    topic_id         BIGSERIAL PRIMARY KEY,
    title            TEXT NOT NULL,
    angle            TEXT,                            -- the specific take for Shoonya
    niche_id         INT REFERENCES niches(niche_id),
    pillar_id        INT REFERENCES content_pillars(pillar_id),
    trend_id         BIGINT REFERENCES trends(trend_id),
    campaign_id      INT REFERENCES campaigns(campaign_id),
    suggested_format TEXT,
    target_platforms TEXT[],
    score_total      NUMERIC,
    score_breakdown  JSONB,                           -- each factor's value, for transparency
    weights_version  INT REFERENCES scoring_weights(weights_version),
    compliance_risk  TEXT NOT NULL DEFAULT 'low' CHECK (compliance_risk IN ('low','review','blocked')),
    status           TEXT NOT NULL DEFAULT 'candidate' CHECK (status IN
                     ('candidate','selected','rejected','scripted','published','expired')),
    rejection_reason TEXT,
    expires_at       TIMESTAMPTZ,                     -- news topics go stale quickly
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    run_id           BIGINT REFERENCES agent_runs(run_id)
);
CREATE INDEX ix_topics_ready ON topics (status, score_total DESC);

CREATE TABLE topic_evidence (                         -- the "research pack" handed to the Script group
    topic_id     BIGINT NOT NULL REFERENCES topics(topic_id) ON DELETE CASCADE,
    evidence_type TEXT NOT NULL CHECK (evidence_type IN ('item','question','hook','keyword','video')),
    evidence_id  BIGINT NOT NULL,
    note         TEXT,
    PRIMARY KEY (topic_id, evidence_type, evidence_id)
);

-- ---------------------------------------------------------------------
-- 6b. FEEDBACK (written by the Analytics Loop)
-- ---------------------------------------------------------------------

CREATE TABLE published_content (
    content_id     BIGSERIAL PRIMARY KEY,
    topic_id       BIGINT REFERENCES topics(topic_id),
    hook_id        BIGINT REFERENCES hooks(hook_id),
    platform       TEXT NOT NULL,
    post_url       TEXT,
    format_label   TEXT,
    published_at   TIMESTAMPTZ NOT NULL
);

CREATE TABLE content_performance (
    content_id     BIGINT NOT NULL REFERENCES published_content(content_id) ON DELETE CASCADE,
    hours_since_post INT NOT NULL,                    -- 1, 24, 72, 168
    views          BIGINT,
    avg_watch_pct  NUMERIC(5,2),
    likes          BIGINT,
    comments       BIGINT,
    shares         BIGINT,
    saves          BIGINT,
    link_clicks    BIGINT,
    app_installs   BIGINT,                            -- from UTM / attribution, if available
    captured_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (content_id, hours_since_post)
);

-- ---------------------------------------------------------------------
-- VIEWS used by downstream agents
-- ---------------------------------------------------------------------

-- Orchestrator: best topics ready to script, respecting compliance
CREATE VIEW v_topic_queue AS
SELECT t.topic_id, t.title, t.angle, p.name AS pillar, n.name AS niche,
       t.suggested_format, t.target_platforms, t.score_total, t.score_breakdown, t.expires_at
FROM topics t
LEFT JOIN content_pillars p ON p.pillar_id = t.pillar_id
LEFT JOIN niches n          ON n.niche_id  = t.niche_id
WHERE t.status = 'candidate'
  AND t.compliance_risk <> 'blocked'
  AND (t.expires_at IS NULL OR t.expires_at > now())
ORDER BY t.score_total DESC;

-- Topic Ranker: how far each pillar is from its planned share over the last 30 days
CREATE VIEW v_pillar_gap_30d AS
SELECT p.pillar_id, p.name, p.target_share_pct,
       COALESCE(100.0 * COUNT(pc.content_id) / NULLIF(SUM(COUNT(pc.content_id)) OVER (), 0), 0) AS actual_share_pct
FROM content_pillars p
LEFT JOIN topics t            ON t.pillar_id = p.pillar_id
LEFT JOIN published_content pc ON pc.topic_id = t.topic_id
                              AND pc.published_at > now() - INTERVAL '30 days'
WHERE p.is_active
GROUP BY p.pillar_id, p.name, p.target_share_pct;

-- Script group: most-asked questions not yet answered
CREATE VIEW v_open_questions AS
SELECT q.question_id, q.question_text, n.name AS niche, q.frequency, q.last_seen_at
FROM audience_questions q
LEFT JOIN niches n ON n.niche_id = q.niche_id
WHERE NOT q.answered
ORDER BY q.frequency DESC, q.last_seen_at DESC;
