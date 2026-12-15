"""FFmpeg helpers shared by the avatar mock and the Video Editor agents."""

from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path

W, H, FPS = 1080, 1920, 30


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
