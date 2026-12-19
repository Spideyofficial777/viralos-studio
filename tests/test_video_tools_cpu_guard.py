"""Tests for low-CPU ffmpeg thumbnail resilience and serialized worker execution."""
from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from unittest import mock

from ViralOS.server.services import video_tools, worker


def test_extract_thumbnail_timeout_returns_false_instead_of_crashing(tmp_path: Path):
    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"fake-mp4")
    out_jpg = tmp_path / "thumb.jpg"

    with mock.patch("ViralOS.server.services.video_tools.shutil.which", return_value="/usr/bin/ffmpeg"), \
         mock.patch(
             "ViralOS.server.services.video_tools.subprocess.run",
             side_effect=subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=20),
         ):
        assert video_tools.extract_thumbnail(vid, out_jpg) is False
        assert not out_jpg.exists()


def test_extract_thumbnail_uses_single_thread_and_keyframe_only(tmp_path: Path):
    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"fake-mp4")
    out_jpg = tmp_path / "thumb.jpg"

    def fake_run(cmd, **kwargs):
        out_jpg.write_bytes(b"\xff\xd8\xff\xd9")
        m = mock.MagicMock()
        m.returncode = 0
        return m

    with mock.patch("ViralOS.server.services.video_tools.shutil.which", return_value="/usr/bin/ffmpeg"), \
         mock.patch("ViralOS.server.services.video_tools.subprocess.run", side_effect=fake_run) as m_run:
        assert video_tools.extract_thumbnail(vid, out_jpg) is True
        cmd = m_run.call_args.args[0]
        assert "-threads" in cmd and cmd[cmd.index("-threads") + 1] == "1"
        assert "-skip_frame" in cmd and cmd[cmd.index("-skip_frame") + 1] == "nokey"


def test_extract_thumbnail_respects_skip_env(tmp_path: Path, monkeypatch):
    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"fake-mp4")
    out_jpg = tmp_path / "thumb.jpg"
    monkeypatch.setenv("VIRALOS_SKIP_THUMBNAILS", "1")
    assert video_tools.extract_thumbnail(vid, out_jpg) is False


def test_execute_job_serializes_with_semaphore():
    active = 0
    max_active = 0
    lock = threading.Lock()

    def slow_job(_job_id: str):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with lock:
            active -= 1

    with mock.patch.object(worker, "_execute_job_locked", side_effect=slow_job):
        threads = [threading.Thread(target=worker.execute_job, args=(f"j{i}",)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert max_active == 1
