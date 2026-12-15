"""Group 4: Video Generator and Group 5: Video Editor.

Video Generator: AI Avatar + Voice Clone + Lip Sync -> one vendor call (generate());
                 Scene Builder + B-Roll Finder       -> find_broll() + the editor's scene timing
Video Editor:    Cut / Caption / Motion / Sound      -> edit()  (template rendering with FFmpeg)
                 Thumbnail Agent                     -> make_thumbnail()
Every video gets a visible AI label and the short disclaimer (IT Rules 2026 labelling + SEBI disclaimer).
"""

from __future__ import annotations

import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .. import media
from ..brand import Brand
from ..integrations.base import AvatarVendor
from . import text as tx


def voiceover(script: dict) -> str:
    return " ".join(sec.get("voiceover", "") for sec in script.get("sections", []))


def find_broll(script: dict, assets_dir: str = "assets/broll") -> list[str]:
    """Matches licensed clips in assets/broll (e.g. Shoonya app screen recordings) to the script by filename keywords."""
    root = Path(assets_dir)
    if not root.exists():
        return []
    words = tx.tokens(voiceover(script))
    return [p.as_posix() for p in sorted(root.glob("*.mp4")) if tx.tokens(p.stem.replace("_", " ")) & words][:3]


def generate(job_id: str, script: dict, brand: Brand, vendor: AvatarVendor, out_dir: str) -> dict:
    out = Path(out_dir) / job_id
    out.mkdir(parents=True, exist_ok=True)
    res = vendor.render(script_text=voiceover(script), persona=brand.avatar, out_path=(out / "raw.mp4").as_posix())
    return {"raw_video": res.video_path, "duration": res.duration_sec, "has_voice": res.has_voice,
            "broll": find_broll(script), "vendor": vendor.name}


def _caption_chunks(script: dict, total: float) -> list[tuple[float, float, str]]:
    """Times each section's on-screen text by its share of spoken words."""
    secs = script.get("sections", [])
    weights = [max(len(s.get("voiceover", "").split()), 1) for s in secs]
    total_w = sum(weights) or 1
    t, out = 0.0, []
    for s, w in zip(secs, weights):
        dur = total * w / total_w
        out.append((round(t, 2), round(t + dur, 2), s.get("on_screen") or s.get("voiceover", "")[:60]))
        t += dur
    return out


def edit(job_id: str, raw_video: str, script: dict, brand: Brand, out_dir: str) -> dict:
    out = Path(out_dir) / job_id
    tmp = out / "_tmp"
    total = media.duration(raw_video)
    colors = brand.brand.get("colors", {})
    font_file = brand.brand.get("font_file")
    font = f"fontfile='{media.ffpath(font_file)}':" if font_file and Path(font_file).exists() else ""
    p = media.px
    end_card = min(2.5, total * 0.2)
    accent = media.hex_color(colors.get("accent", "#F2A623"))
    label = media.textfile(tmp, "ai.txt", brand.compliance.get("ai_label", "AI-generated"), width=40)
    disc = media.textfile(tmp, "disc.txt", brand.compliance.get("short_disclaimer", ""), width=48)
    name = media.textfile(tmp, "brand.txt", brand.name, width=40)
    cta = media.textfile(tmp, "cta.txt", script.get("cta", ""), width=20)
    # 1) end card background, 2) timed captions, 3) end card text, 4) labels on top for the whole video
    filters = [f"drawbox=x=0:y=0:w=iw:h=ih:color={accent}@0.92:t=fill:enable='gte(t,{total - end_card:.2f})'"]
    for i, (a, b, text) in enumerate(_caption_chunks(script, total - end_card)):
        f = media.textfile(tmp, f"cap{i}.txt", text, width=18)
        filters.append(
            f"drawtext={font}textfile='{media.ffpath(f)}':fontsize={p(64)}:fontcolor=white:line_spacing={p(12)}:"
            f"box=1:boxcolor=black@0.55:boxborderw={p(24)}:x=(w-text_w)/2:y=h*0.62:enable='between(t,{a},{b})'")
    filters += [
        f"drawtext={font}textfile='{media.ffpath(cta)}':fontsize={p(70)}:fontcolor=black:x=(w-text_w)/2:"
        f"y=(h-text_h)/2:enable='gte(t,{total - end_card:.2f})'",
        f"drawtext={font}textfile='{media.ffpath(label)}':fontsize={p(34)}:fontcolor=white:box=1:boxcolor=black@0.7:"
        f"boxborderw={p(12)}:x={p(40)}:y={p(60)}",
        f"drawtext={font}textfile='{media.ffpath(name)}':fontsize={p(40)}:fontcolor=white:box=1:boxcolor=black@0.35:"
        f"boxborderw={p(10)}:x=w-text_w-{p(40)}:y={p(60)}",
        f"drawtext={font}textfile='{media.ffpath(disc)}':fontsize={p(30)}:fontcolor=white:box=1:"
        f"boxcolor=black@0.7:boxborderw={p(10)}:x=(w-text_w)/2:y=h-{p(140)}",
    ]
    final = (out / "final.mp4").as_posix()
    media.ffmpeg("-i", raw_video, "-vf", ",".join(filters), *media.X264, "-c:a", "aac",
                 "-movflags", "+faststart", final)
    thumb = make_thumbnail(script.get("hook") or script.get("title", ""), brand, (out / "thumbnail.jpg").as_posix())
    return {"final_video": final, "thumbnail": thumb, "duration": total}


def make_thumbnail(headline: str, brand: Brand, path: str) -> str:
    p = media.px
    colors = brand.brand.get("colors", {})
    img = Image.new("RGB", (media.W, media.H), colors.get("primary", "#1F3A5F"))
    d = ImageDraw.Draw(img)
    font_file = brand.brand.get("font_file")
    try:
        big = ImageFont.truetype(font_file, p(96))
        small = ImageFont.truetype(font_file, p(48))
    except (OSError, TypeError):
        big = small = ImageFont.load_default()
    d.rectangle([0, p(1380), media.W, p(1400)], fill=colors.get("accent", "#F2A623"))
    y = p(560)
    for line in textwrap.wrap(headline, width=16)[:6]:
        w = d.textlength(line, font=big)
        d.text(((media.W - w) / 2, y), line, font=big, fill=colors.get("text", "#FFFFFF"))
        y += p(120)
    d.text((p(60), p(1440)), brand.name, font=small, fill=colors.get("accent", "#F2A623"))
    d.text((p(60), p(1520)), brand.compliance.get("ai_label", "AI-generated"), font=small, fill="#DDDDDD")
    img.save(path, "JPEG", quality=90)
    return path
