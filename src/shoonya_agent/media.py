"""FFmpeg helpers shared by the avatar mock and the Video Editor agents."""

from __future__ import annotations

import json
import os
import subprocess
import textwrap
from pathlib import Path

# Output size. Production: 1080x1920. Small hosts (e.g. Render free, 512 MB) can set VIDEO_WIDTH=720 VIDEO_HEIGHT=1280.
W = int(os.environ.get("VIDEO_WIDTH", "1080"))
H = int(os.environ.get("VIDEO_HEIGHT", "1920"))
FPS = 30
S = W / 1080            # layout scale factor; every pixel size below is designed at 1080 wide

# Low-memory H.264 settings: one thread and a short lookahead keep the encoder well under 200 MB.
X264 = ["-c:v", "libx264", "-preset", "veryfast", "-threads", "1", "-x264-params", "rc-lookahead=10",
        "-pix_fmt", "yuv420p"]


def px(n: float) -> int:
    return max(1, int(round(n * S)))


def ffmpeg(*args: str) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {res.stderr.strip()[:2000]}")


def duration(path: str) -> float:
    res = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
                         capture_output=True, text=True, check=True)
    return float(json.loads(res.stdout)["format"]["duration"])


def textfile(directory: Path, name: str, text: str, width: int = 26) -> str:
    """drawtext reads text from a file, which avoids escaping problems with ':' '%' and quotes."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("\n".join(textwrap.wrap(text, width=width)) or " ", encoding="utf-8")
    return path.as_posix()


def hex_color(c: str) -> str:
    return "0x" + c.lstrip("#")


def ffpath(p: str) -> str:
    """Escape a path for use inside an ffmpeg filter argument."""
    return p.replace("\\", "/").replace(":", r"\:").replace("'", r"\'")
