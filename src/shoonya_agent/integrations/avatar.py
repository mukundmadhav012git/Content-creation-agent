"""AI avatar + voice + lip sync vendors (the Video Generator group's external dependency).

Most vendors render presenter, cloned voice and lip sync in a single API call,
so one adapter covers AI Avatar, Voice Clone and Lip Sync. Pick the vendor in
Phase 0 after testing Hindi/Hinglish quality, then implement VendorAvatar.render.
"""

from __future__ import annotations

from pathlib import Path

from .. import media
from .base import IntegrationNotReady, RenderResult


class MockAvatarVendor:
    """Renders a branded placeholder 'presenter' clip (silent) of the right length using FFmpeg."""

    name = "mock"

    def __init__(self, bg_color: str = "#1F3A5F", font_file: str | None = None):
        self.bg, self.font = bg_color, font_file

    def render(self, *, script_text: str, persona: dict, out_path: str) -> RenderResult:
        words = len(script_text.split())
        dur = max(8.0, round(words / 2.6, 1))       # ~156 words per minute speaking pace
        tmp = Path(out_path).parent / "_tmp"
        label = media.textfile(tmp, "presenter.txt", f"{persona.get('persona_name', 'Presenter')} (mock avatar)")
        font = f"fontfile='{media.ffpath(self.font)}':" if self.font else ""
        p = media.px
        vf = (f"drawbox=x={p(290)}:y={p(420)}:w={p(500)}:h={p(640)}:color=white@0.12:t=fill,"
              f"drawbox=x={p(440)}:y={p(520)}:w={p(200)}:h={p(200)}:color=white@0.25:t=fill,"
              f"drawtext={font}textfile='{media.ffpath(label)}':fontcolor=white@0.8:fontsize={p(38)}:"
              f"x=(w-text_w)/2:y={p(330)}")
        media.ffmpeg(
            "-f", "lavfi", "-i", f"color=c={media.hex_color(self.bg)}:s={media.W}x{media.H}:d={dur}:r={media.FPS}",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", str(dur), "-vf", vf, *media.X264,
            "-c:a", "aac", "-shortest", out_path,
        )
        return RenderResult(video_path=out_path, duration_sec=dur, has_voice=False)


class VendorAvatar:
    """Template for the chosen vendor. Typical flow: create video job (script, avatar id, voice id,
    9:16, language) -> poll job status -> download MP4 to out_path."""

    def __init__(self, name: str, api_key: str):
        self.name, self.api_key = name, api_key

    def render(self, *, script_text: str, persona: dict, out_path: str) -> RenderResult:
        raise IntegrationNotReady(
            f"Avatar vendor '{self.name}' is not implemented yet: add its create/poll/download calls here")
