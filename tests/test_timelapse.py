import shutil

import pytest
from PIL import Image

from print_warden import timelapse


async def test_too_few_frames(tmp_path):
    assert await timelapse.render(tmp_path) is None


async def test_missing_ffmpeg_is_not_fatal(tmp_path):
    for i in range(2):
        Image.new("RGB", (8, 8)).save(tmp_path / f"L{i:05d}.jpg")
    assert await timelapse.render(tmp_path, ffmpeg="/nonexistent/ffmpeg") is None


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
async def test_renders_mp4(tmp_path):
    for i in range(3):
        Image.new("RGB", (33, 17), (i * 80, 0, 0)).save(tmp_path / f"L{i:05d}.jpg")
    out = await timelapse.render(tmp_path)
    assert out is not None and out.stat().st_size > 0


def test_short_prints_play_long_enough():
    assert timelapse.input_fps(21) == 2.1  # the 21-layer badge: ~10 s instead of 0.7 s
    assert timelapse.input_fps(84) == 8.4  # the 84-layer cube: 10 s instead of 2.8 s
    assert (
        timelapse.input_fps(5) == timelapse.MIN_FPS
    )  # never slower than 2 frames a second
    assert (
        timelapse.input_fps(430) == timelapse.MAX_FPS
    )  # a long print stays at 30 fps (14 s)


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="ffprobe not installed")
async def test_a_short_print_makes_a_video_worth_watching(tmp_path):
    import asyncio
    import json

    for i in range(21):
        Image.new("RGB", (64, 48), (i * 12, 0, 0)).save(tmp_path / f"L{i:05d}.jpg")
    out = await timelapse.render(tmp_path)
    assert out is not None
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "stream=r_frame_rate,codec_name,pix_fmt:format=duration",
        "-of", "json", str(out), stdout=asyncio.subprocess.PIPE,
    )  # fmt: skip
    info = json.loads((await proc.communicate())[0])
    stream = info["streams"][0]
    assert (stream["codec_name"], stream["pix_fmt"], stream["r_frame_rate"]) == (
        "h264",
        "yuv420p",
        "30/1",
    )
    assert (
        11.0 <= float(info["format"]["duration"]) <= 13.0
    )  # 21 frames at 2.1 fps, then the last held 2 s


def test_problems_name_too_few_frames_a_frozen_camera_and_failed_snapshots(tmp_path):
    assert timelapse.problems(tmp_path / "none", None) == []
    for i in range(3):
        Image.new("RGB", (8, 8), (i * 80, 0, 0)).save(tmp_path / f"L{i:05d}.jpg")
    assert timelapse.problems(tmp_path, 21) == [
        "3 frame(s) for 21 layers"
    ]  # garagex4's
    assert timelapse.problems(tmp_path, 5) == []  # too short to judge
    assert timelapse.problems(tmp_path, 6, failed=2) == ["2 snapshot(s) failed"]
    for i in range(3):
        Image.new("RGB", (8, 8)).save(tmp_path / f"L{i:05d}.jpg")
    assert timelapse.problems(tmp_path, 4) == [
        "every frame is the same picture (is the camera frozen?)"
    ]
