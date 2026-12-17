"""End-to-end tests in mock mode: every agent group runs, including real FFmpeg rendering."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from shoonya_agent.db import session_scope
from shoonya_agent.models import (AgentRun, ContentJob, ContentPerformance, PublishedContent, ScoringWeights,
                                  Topic, Video)

LATER = datetime.now(timezone.utc) + timedelta(days=15)


def test_research_cycle_ranks_topics_and_blocks_tips(pipeline):
    out = pipeline.research_cycle()
    assert out["researcher.collect"] > 0 and out["competitor.track"] > 0
    with session_scope() as s:
        topics = s.scalars(select(Topic)).all()
        assert len(topics) >= 5
        blocked = [t for t in topics if t.status == "rejected"]
        assert blocked and all(t.compliance_risk == "blocked" for t in blocked)
        assert s.scalars(select(Video).where(Video.is_viral.is_(True))).first() is not None
        best = max((t for t in topics if t.status == "candidate"), key=lambda t: t.score_total)
        assert set(best.score_breakdown) >= {"momentum", "strategy_fit", "audience_demand", "freshness", "risk"}
        assert best.why_now and best.publish_window and best.category
        assert best.evidence["top_items"]
        assert s.scalars(select(AgentRun).where(AgentRun.status == "failed")).first() is None


def test_full_content_flow_with_revision_publish_and_analytics(pipeline):
    pipeline.research_cycle()
    [job_id] = pipeline.plan_and_start(limit=1)
    with session_scope() as s:
        job = s.get(ContentJob, job_id)
        assert job.status == "awaiting_approval"
        assert Path(job.final_video_path).exists() and Path(job.thumbnail_path).exists()
        assert "AI-generated" in job.caption and "market risks" in job.caption
        first_raw = job.raw_video_path

    assert pipeline.decide(job_id, "reject", "video", "make captions bigger", "qa") == "awaiting_approval"
    with session_scope() as s:
        events = [h["event"] for h in s.get(ContentJob, job_id).history]
    assert events.count("script_written") == 1 and events.count("video_generated") == 2   # video-only revision

    assert pipeline.decide(job_id, "approve", reviewer="qa") == "scheduled"
    with pytest.raises(ValueError):
        pipeline.decide(job_id, "approve")                      # no longer waiting

    # Publishing two weeks later. If the script makes a time-sensitive claim it is held back
    # for a person instead of going out with a stale session behind it; an evergreen one goes.
    out = pipeline.publish_due(now=LATER)
    if out.get("held_for_reapproval"):
        with session_scope() as s:
            assert s.get(ContentJob, job_id).status == "needs_reapproval"
        pipeline.decide(job_id, "approve", reviewer="qa")       # a human looked and accepted it
        out = pipeline.publish_due(now=LATER)
    assert out["published"] == 2 and out["failed"] == 0
    assert pipeline.publish_due(now=LATER)["published"] == 0    # nothing is published twice
    res = pipeline.analytics_cycle(now=LATER + timedelta(days=2))
    assert res["collected"] == 2
    with session_scope() as s:
        assert s.get(ContentJob, job_id).status == "published"
        assert {p.platform for p in s.scalars(select(PublishedContent)).all()} == {"instagram", "youtube"}
        assert s.scalars(select(ContentPerformance)).first() is not None
    assert first_raw


def test_compliance_failure_stops_after_retries(pipeline, monkeypatch):
    from shoonya_agent.agents import script

    def bad_script(*a, **k):
        return {"title": "x", "hook": "guaranteed profit every week",
                "sections": [{"label": "hook", "voiceover": "guaranteed profit every week", "on_screen": "x"}],
                "caption": "x", "claims": [], "cta": "x", "hashtags": []}

    monkeypatch.setattr(script, "write_script", bad_script)
    pipeline.research_cycle()
    [job_id] = pipeline.plan_and_start(limit=1)
    with session_scope() as s:
        job = s.get(ContentJob, job_id)
        assert job.status == "compliance_failed"
        assert job.final_video_path is None                     # nothing rendered, nothing sent for approval
        assert s.get(Topic, job.topic_id).status == "rejected"


def test_learning_updates_weights_after_enough_posts(pipeline):
    from shoonya_agent.agents import analytics

    with session_scope() as s:
        for i in range(6):
            t = Topic(title=f"t{i}", pillar="Education", score_breakdown={
                "velocity": i / 5, "audience_fit": 0.5, "strategy_fit": 0.5, "competitor_proof": 1 - i / 5,
                "question_demand": 0.5, "freshness": 1.0})
            s.add(t)
            s.flush()
            j = ContentJob(topic_id=t.id)
            s.add(j)
            s.flush()
            pc = PublishedContent(job_id=j.id, topic_id=t.id, platform="instagram", status="published",
                                  scheduled_for=datetime.now(timezone.utc), published_at=datetime.now(timezone.utc))
            s.add(pc)
            s.flush()
            s.add(ContentPerformance(content_id=pc.id, hours_since_post=24, metrics={"views": 1000 * (i + 1)}))
        s.flush()
        summary = analytics.learn(s)
    assert summary["weights_updated"] and summary["version"] == 2
    w = summary["new_weights"]
    assert w["velocity"] > w["competitor_proof"]          # velocity tracked performance, competitor proof did not
    assert abs(sum(w.values()) - 1) < 0.01
    with session_scope() as s:
        assert len(s.scalars(select(ScoringWeights).where(ScoringWeights.is_active.is_(True))).all()) == 1


def test_api_endpoints(pipeline):
    from shoonya_agent.api import create_app

    client = TestClient(create_app(pipeline))
    assert client.get("/health").json()["llm"] == "mock"
    assert "Shoonya content intelligence" in client.get("/").text
    assert client.post("/cycles/research").status_code == 200
    topics = client.get("/topics").json()
    assert topics
    job_id = client.post("/content-jobs", json={"topic_id": topics[0]["id"]}).json()["job_id"]
    detail = client.get(f"/content-jobs/{job_id}").json()
    assert detail["status"] == "awaiting_approval"
    assert client.get(f"/media/{job_id}/thumbnail.jpg").status_code == 200
    assert client.get("/media/../../etc/passwd").status_code == 404
    r = client.post(f"/content-jobs/{job_id}/decision", json={"decision": "approve", "reviewer": "api"})
    assert r.json()["status"] == "scheduled"
    assert client.post(f"/content-jobs/{job_id}/decision", json={"decision": "approve"}).status_code == 409
    assert client.post("/slack/actions", data={"payload": "{}"}).status_code == 401


def test_approval_survives_restart_without_durable_checkpoints(pipeline):
    from shoonya_agent.pipeline import Pipeline

    pipeline.research_cycle()
    [job_id] = pipeline.plan_and_start(limit=1)
    fresh = Pipeline()                                    # new process: in-memory checkpoints are gone
    assert fresh.decide(job_id, "approve", reviewer="qa") == "scheduled"


def test_agent_views_and_script_preview_reused_by_video(pipeline, monkeypatch):
    from shoonya_agent.agents import script as script_agent
    from shoonya_agent.api import create_app

    client = TestClient(create_app(pipeline))
    client.post("/cycles/research")
    research = client.get("/research").json()
    top = research["topics"][0]
    assert top["region"] and len(top["why"]["factors"]) == 7 and top["why"]["reasons"]
    assert all(f["value_pct"] is None or 0 <= f["value_pct"] <= 100 for f in top["why"]["factors"])
    assert research["blocked"]
    comp = client.get("/competitors").json()
    assert comp["posts"][0]["x_median"] >= comp["posts"][-1]["x_median"] and comp["winning_formats"]

    draft = client.post(f"/topics/{top['id']}/script").json()
    assert draft["hook_options"] and draft["why_viral"] and draft["compliance"]["passed"]
    parts = {m["from"] for m in draft["inputs"]["mapping"]}
    assert {"research", "competitor"} <= parts            # both agents feed the script
    assert client.get(f"/topics/{top['id']}/script").json()["title"] == draft["title"]

    calls = []
    real = script_agent.write_script
    monkeypatch.setattr(script_agent, "write_script", lambda *a, **k: calls.append(1) or real(*a, **k))
    job_id = client.post("/content-jobs", json={"topic_id": top["id"]}).json()["job_id"]
    detail = client.get(f"/content-jobs/{job_id}").json()
    assert detail["status"] == "awaiting_approval" and detail["script"]["hook"] == draft["hook"]
    assert calls == []                                    # video reused the preview: no second script


def test_access_link_overview_evidence_and_budget(pipeline, monkeypatch):
    from shoonya_agent.api import create_app

    pipeline.settings.api_key = "secret-key"
    client = TestClient(create_app(pipeline), base_url="https://testserver")
    assert client.get("/overview").status_code == 401
    assert client.get("/access?key=wrong").status_code == 401
    pipeline.settings.api_key = "abc+def="
    assert client.get("/access?key=abc%2Bdef", follow_redirects=False).status_code == 200   # missing '=' is fine
    assert client.get("/access?key=abc+def=", follow_redirects=False).status_code == 200    # '+' read as space
    pipeline.settings.api_key = "secret-key"
    # The link serves the dashboard at its own URL, so the address bar stays shareable.
    r = client.get("/access?key=secret-key", follow_redirects=False)
    assert r.status_code == 200 and "sa_access" in r.headers["set-cookie"]
    assert "Shoonya content intelligence" in r.text
    # A viewer whose browser refuses the cookie still gets in with the key on the request.
    assert client.get("/overview?key=secret-key").status_code == 200
    assert client.get("/overview", headers={"x-api-key": "secret-key"}).status_code == 200
    client.cookies.set("sa_access", "secret-key")
    assert client.post("/cycles/research").status_code == 200
    o = client.get("/overview").json()
    assert o["signals"] > 0 and o["ticker"] and o["sample"] is True
    post = client.get("/competitors").json()["posts"][0]
    ev = client.get(f"/evidence/{post['item_id']}").json()
    assert ev["source"]["live_source"]["name"] == "YouTube Data API v3" or ev["platform"] == "instagram"
    assert ev["snapshots"] and ev["viral_calc"]["x_median"] is not None
    pipeline.settings.daily_token_budget = 0
    assert client.post("/cycles/research").status_code == 429


def test_a_stale_market_claim_is_held_back_before_publishing(pipeline):
    """A script that says 'aaj' must not go out two weeks later without a person seeing it."""
    from shoonya_agent.models import PublishedContent

    pipeline.research_cycle()
    [job_id] = pipeline.plan_and_start(limit=1)
    with session_scope() as s:
        job = s.get(ContentJob, job_id)
        job.script = {**(job.script or {}), "hook": "Aaj Nifty 2% gira",
                      "sections": [{"label": "hook", "voiceover": "Aaj Nifty 2% gira, 450 points down."}]}
    pipeline.decide(job_id, "approve", reviewer="qa")

    out = pipeline.publish_due(now=LATER)
    assert out["published"] == 0 and out["held_for_reapproval"]
    with session_scope() as s:
        assert s.get(ContentJob, job_id).status == "needs_reapproval"
        assert all(r.status == "scheduled" for r in s.scalars(select(PublishedContent)).all())

    pipeline.decide(job_id, "approve", reviewer="head-of-marketing")   # accepted with eyes open
    with session_scope() as s:
        job = s.get(ContentJob, job_id)
        assert job.revalidation["accepted_by"] == "head-of-marketing"
        assert len(s.scalars(select(PublishedContent)).all()) == 2     # no second set of slots
    assert pipeline.publish_due(now=LATER)["published"] == 2
