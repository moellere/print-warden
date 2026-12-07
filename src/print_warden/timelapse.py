"""Timelapse assembly: the per-layer frames of one print become an mp4 next to them.

One frame is taken per layer, so a short print has few frames: at a fixed 30 fps a 21-layer badge was 0.7 s and an
84-layer cube 2.8 s, over before a phone had shown it. `input_fps` plays the frames at whatever rate makes the
video about `TARGET_S` long, between `MIN_FPS` and `MAX_FPS` (a long print stays at 30 fps and runs longer). The
output is always encoded at 30 fps, which every player handles, and the last frame (the finished part) is held for
`HOLD_S`.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

log = logging.getLogger(__name__)

TARGET_S = 10.0
MIN_FPS = 2.0
MAX_FPS = 30.0
OUT_FPS = 30
HOLD_S = 2.0


def input_fps(frames: int) -> float:
    """The rate the layer frames play at: about `TARGET_S` of video, within `MIN_FPS`..`MAX_FPS`."""
    return round(max(MIN_FPS, min(MAX_FPS, frames / TARGET_S)), 3)


async def render(
    frames: Path,
    ffmpeg: str = "ffmpeg",
    fps: float | None = None,
    timeout_s: float = 300,
) -> Path | None:
    n = len(list(frames.glob("*.jpg")))
    if n < 2:
        return None
    fps = fps or input_fps(n)
    out = frames / "timelapse.mp4"
    cmd = [
        ffmpeg,
        "-y",
        "-loglevel",
        "error",
        "-framerate",
        str(fps),
        "-pattern_type",
        "glob",
        "-i",
        str(frames / "*.jpg"),
        "-vf",
        f"scale=trunc(iw/2)*2:trunc(ih/2)*2,tpad=stop_mode=clone:stop_duration={HOLD_S:g}",
        "-r",
        str(OUT_FPS),
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(out),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except OSError as e:
        log.warning("timelapse: cannot run %s: %s", ffmpeg, e)
        return None
    try:
        msg, _ = await asyncio.wait_for(proc.communicate(), timeout_s)
    except TimeoutError:
        proc.kill()
        log.warning("timelapse %s: ffmpeg timed out", frames)
        return None
    if proc.returncode != 0 or not out.exists():
        log.warning("timelapse %s: %s", frames, msg.decode(errors="ignore")[-500:])
        return None
    return out
