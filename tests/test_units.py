from datetime import datetime, timedelta, timezone

from shoonya_agent.agents import approval, script
from shoonya_agent.agents import text as tx
from shoonya_agent.llm import LLM


# ---------------------------------------------------------------- clustering
def test_cluster_groups_same_subject_and_separates_different_ones():
    items = [
        (1, "What is a stop loss and why most beginners set it wrong"),
        (2, "Can someone explain stop loss? I am new and confused about stop loss"),
        (3, "stop loss meaning"),
        (4, "How margin trading works and why it is risky"),
        (5, "Demat account vs trading account: the real difference"),
    ]
    groups = tx.cluster(items)
    assert [1, 2, 3] in groups
    assert any(g == [4] for g in groups) and any(g == [5] for g in groups)


def test_question_detection():
    assert tx.is_question("Can someone explain F&O?")
    assert tx.is_question("SIP kaise shuru karein")
    assert not tx.is_question("Nifty closes higher")


# ---------------------------------------------------------------- compliance
def _script(**over):
    base = {"title": "Stop loss explained", "hook": "Most beginners get stop loss wrong",
            "sections": [{"label": "hook", "voiceover": "Most beginners get stop loss wrong", "on_screen": "Stop loss"}],
            "caption": "Stop loss explained simply.", "claims": []}
    base.update(over)
    return base


def test_clean_script_passes_and_disclaimer_is_added(brand):
    sc = _script()
    res = script.compliance_check(LLM(), brand, sc)
    assert res["passed"]
    assert brand.compliance["short_disclaimer"] in sc["caption"]
    assert "added disclaimer to caption" in res["fixed"]


def test_banned_phrase_and_return_promise_are_blocked(brand):
    res = script.compliance_check(LLM(), brand, _script(hook="Sure shot way to get guaranteed returns of 20% monthly"))
    assert not res["passed"]
    kinds = " ".join(i["issue"] for i in res["issues"])
    assert "sure shot" in kinds and "promise of returns" in kinds


def test_buy_call_and_unverified_brand_claim_are_blocked(brand):
    res = script.compliance_check(LLM(), brand, _script(
        sections=[{"label": "point", "voiceover": "Buy this stock before Friday", "on_screen": "Buy now"}],
        claims=["Shoonya has the fastest app in India"]))
    issues = " ".join(i["issue"] for i in res["issues"])
    assert not res["passed"] and "buy/sell call" in issues and "unverified claim" in issues


# ---------------------------------------------------------------- scheduler
def test_scheduler_respects_daily_cap_and_blackout(pipeline, brand):
    from shoonya_agent.db import session_scope
    from shoonya_agent.models import ContentJob, PublishedContent, Topic

    now = datetime(2027, 1, 4, 3, 0, tzinfo=timezone.utc)          # 08:30 IST, before the 09:30 window
    brand.posting["blackout_dates"] = ["2027-01-05"]
    with session_scope() as s:
        t = Topic(title="t", pillar="Education")
        s.add(t)
        s.flush()
        job = ContentJob(topic_id=t.id)
        s.add(job)
        s.flush()
        slots = []
        for _ in range(3):
            row = approval.create_schedule(s, brand, job, ["instagram"], now)[0]
            s.flush()
            slots.append(row.scheduled_for)
    ist = [x.astimezone(timezone(timedelta(hours=5, minutes=30))) for x in slots]
    assert [d.strftime("%d %H:%M") for d in ist] == ["04 09:30", "04 19:30", "06 09:30"]   # cap 2/day, 5th blacked out


# ---------------------------------------------------------------- revision routing
def test_feedback_routes(brand):
    llm = LLM()
    assert approval.plan_revision(llm, brand, {"category": "video", "feedback": "logo too small"}, 0)["route"] == "video"
    assert approval.plan_revision(llm, brand, {"category": "compliance", "feedback": "x"}, 0)["route"] == "script"
    assert approval.plan_revision(llm, brand, {"category": "script"}, 3)["route"] == "stop"


# ---------------------------------------------------------------- live LLM path (fake client, no network)
def test_llm_live_path_uses_tool_output_and_falls_back(env):
    from types import SimpleNamespace

    from shoonya_agent.settings import Settings

    llm = LLM(Settings(anthropic_api_key="test", force_mock=False))
    tool = SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"data": [{"a": 1}]})],
                           usage=SimpleNamespace(input_tokens=10, output_tokens=5), stop_reason="tool_use")
    llm._client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: tool))
    assert llm.json(agent="t", system="s", prompt="p", mock=lambda: None) == [{"a": 1}]
    assert llm.tokens_used == 15
    broken = SimpleNamespace(content=[SimpleNamespace(type="text", text='[{"a": 1 "b"}]')],
                             usage=SimpleNamespace(input_tokens=1, output_tokens=1), stop_reason="end_turn")
    llm._client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: broken))
    assert llm.json(agent="t", system="s", prompt="p", mock=lambda: ["fallback"]) == ["fallback"]
    assert llm.fallbacks == 1


def test_placeholders_are_blocked(brand):
    res = script.compliance_check(LLM(), brand, _script(
        sections=[{"label": "point", "voiceover": "Nifty fell [X]% as [SECTOR_1] weakened", "on_screen": "x"}]))
    assert not res["passed"] and "unfilled placeholders" in res["issues"][0]["issue"]


def test_messy_llm_output_does_not_crash_ranking(pipeline, monkeypatch):
    from shoonya_agent.llm import LLM

    real = LLM.json

    def messy(self, *, agent, system, prompt, mock, max_tokens=None):
        out = mock()
        if agent == "topic_ranker":
            out[0]["audience_fit"] = None
            out.append("garbage")
        if agent == "hook_scorer":
            out[0]["score"] = "high"
        return out

    monkeypatch.setattr(LLM, "json", messy)
    pipeline.research_cycle()
    assert pipeline.plan_and_start(limit=1)
