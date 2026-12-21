"""Group 2: Competitor Researcher agents.

Profile Tracker + 24h Video Watcher -> track()           (plain code)
View Counter + Viral Picker         -> score_virality()  (plain code; benchmarks come from the data)
Format Decoder                      -> decode_formats()  (LLM)
"""

from __future__ import annotations

import logging
import re
from statistics import median

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..brand import Brand
from ..integrations.base import CompetitorSource, IntegrationNotReady
from ..llm import LLM
from ..models import Hook, RawItem, Video
from .research import upsert_item

log = logging.getLogger(__name__)

VIRAL_MULTIPLE = 2.0   # a video is viral when it beats its own account's median by this multiple


def track(s: Session, sources: dict[str, CompetitorSource], brand: Brand, hours: int = 72) -> int:
    count = 0
    for comp in brand.competitors:
        src = sources.get(comp.platform)
        if src is None:
            continue
        try:
            items = src.fetch_recent(comp.handle, hours=hours)
        except IntegrationNotReady as exc:
            log.warning("%s", exc)
            continue
        except Exception:  # noqa: BLE001
            log.exception("competitor %s on %s failed", comp.handle, comp.platform)
            continue
        for it in items:
            row = upsert_item(s, it, brand, source_type="competitor")
            video = s.scalar(select(Video).where(Video.item_id == row.id))
            if video is None:
                video = Video(item_id=row.id, owner_type="competitor", platform=it.platform, handle=comp.handle,
                              hook_text=it.title)
                s.add(video)
            m = it.metrics
            video.views = m.get("views")
            video.engagement = int((m.get("likes") or 0) + (m.get("comments") or 0) * 3 + (m.get("shares") or 0) * 5)
            video.followers = it.followers
            count += 1
    return count


def score_virality(s: Session) -> dict[str, float]:
    """Scores each video against its own account's median, so big and small accounts compare fairly.
    Returns the per-platform benchmark (the value a video needs to count as viral)."""
    videos = s.scalars(select(Video).where(Video.owner_type == "competitor")).all()
    by_handle: dict[str, list[Video]] = {}
    for v in videos:
        by_handle.setdefault(f"{v.platform}:{v.handle}", []).append(v)
    benchmarks: dict[str, list[float]] = {}
    for key, vids in by_handle.items():
        use_views = all(v.views for v in vids)
        values = [float(v.views if use_views else v.engagement) for v in vids]
        base = median(values) or 1.0
        for v, val in zip(vids, values):
            v.viral_score = round(val / base, 3)
            v.is_viral = v.viral_score >= VIRAL_MULTIPLE
        benchmarks.setdefault(key.split(":")[0], []).append(base * VIRAL_MULTIPLE)
    return {p: round(median(vals)) for p, vals in benchmarks.items()}


def _mock_format(title: str) -> tuple[str, str]:
    t = title.lower()
    if re.search(r"\b\d+\s+(things|reasons|mistakes|ways)", t):
        return "listicle", "number"
    if t.startswith(("stop ", "don't", "never ")):
        return "myth-buster", "mistake"
    if "why" in t or "today" in t:
        return "news reaction", "curiosity"
    if t.startswith("i "):
        return "story", "story"
    return "explainer", "analogy" if "analogy" in t else "statement"


def _video_id(value: object) -> int | None:
    """The prompt lists each row as "video 610", so a model often answers "video 610" rather than
    610. SQLite quietly matched nothing and the step looked fine; Postgres rejects the string
    outright and took the whole step down. Read the number out of whatever came back, and let
    the caller check it against the rows we actually asked about."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    digits = re.findall(r"\d+", str(value))
    return int(digits[0]) if len(digits) == 1 else None


def decode_formats(s: Session, llm: LLM, brand: Brand) -> int:
    todo = s.scalars(select(Video).where(Video.is_viral.is_(True), Video.format_label.is_(None))
                     .order_by(Video.viral_score.desc()).limit(12)).all()   # fits one model reply; rest next run
    if not todo:
        return 0
    items = {v.id: s.get(RawItem, v.item_id) for v in todo}

    def mock():
        out = []
        for v in todo:
            label, pattern = _mock_format(items[v.id].title or "")
            out.append({"video_id": v.id, "format_label": label, "hook_text": items[v.id].title,
                        "hook_pattern": pattern, "why_it_works": "Clear promise in the first line"})
        return out

    prompt = ("These competitor videos outperformed their account's usual views. For each, return "
              "{video_id, format_label (explainer|myth-buster|listicle|news reaction|story|screen demo|other), "
              "hook_text (the opening line), hook_pattern (question|number|mistake|myth|story|curiosity|statement), "
              "why_it_works (one sentence)} as a JSON list. Describe the format only; do not copy claims.\n\n"
              + "\n".join(f"video {v.id} ({v.platform}, {v.viral_score}x median): {items[v.id].title} | "
                          f"{(items[v.id].body_text or '')[:300]}" for v in todo))
    results = llm.json(agent="format_decoder", system=brand.system_context(), prompt=prompt, mock=mock)
    allowed = {v.id: v for v in todo}
    labelled = 0
    for r in results:
        if not isinstance(r, dict):
            continue
        v = allowed.get(_video_id(r.get("video_id")))
        if v is None:                 # unparseable, or a row we never asked about
            continue
        labelled += 1
        v.format_label = r.get("format_label")
        v.hook_text = r.get("hook_text") or v.hook_text
        if v.hook_text and not s.scalar(select(Hook).where(Hook.text == v.hook_text)):
            s.add(Hook(text=v.hook_text, origin="competitor", pattern=r.get("hook_pattern"),
                       score=min(1.0, 0.5 + v.viral_score / 20)))
    return labelled
