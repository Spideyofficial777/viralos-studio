"""FFmpeg video pre-flight inspection & low-CPU thumbnail generator."""
import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict

log = logging.getLogger("viralos.video_tools")


def inspect_video(video_path: Path) -> Dict:
    """Return width, height, duration_sec, and has_audio via ffprobe (safe fallback if absent)."""
    if not shutil.which("ffprobe") or not video_path.exists():
        return {"width": 0, "height": 0, "duration_sec": 0.0, "has_audio": True}
    try:
        r = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries",
                "stream=codec_type,width,height:format=duration",
                "-of", "json", str(video_path),
            ],
            capture_output=True, text=True, timeout=15, check=False,
        )
        data = json.loads(r.stdout or "{}")
        streams = data.get("streams") or []
        v = next((s for s in streams if s.get("codec_type") == "video"), {})
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        dur = float((data.get("format") or {}).get("duration") or 0.0)
        return {
            "width": int(v.get("width") or 0),
            "height": int(v.get("height") or 0),
            "duration_sec": round(dur, 1),
            "has_audio": has_audio,
        }
    except Exception as exc:
        log.warning("ffprobe skipped for %s: %s", video_path.name, exc)
        return {"width": 0, "height": 0, "duration_sec": 0.0, "has_audio": True}


def extract_thumbnail(video_path: Path, out_jpg: Path) -> bool:
    """Extract a lightweight single-threaded keyframe thumbnail for the dashboard.

    Never raises on timeout or ffmpeg error so low-CPU containers never fail uploads
    over a preview thumbnail.
    """
    if (os.environ.get("VIRALOS_SKIP_THUMBNAILS") or "").strip().lower() in ("1", "true", "yes"):
        return False
    if not shutil.which("ffmpeg") or not video_path.exists():
        return False
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    try:
        r = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-threads", "1",
                "-skip_frame", "nokey",
                "-ss", "1",
                "-i", str(video_path),
                "-frames:v", "1",
                "-vf", "scale=270:-2",
                "-q:v", "6",
                str(out_jpg),
            ],
            capture_output=True, timeout=20, check=False,
        )
        ok = r.returncode == 0 and out_jpg.exists() and out_jpg.stat().st_size > 0
        if not ok:
            out_jpg.unlink(missing_ok=True)
        return ok
    except subprocess.TimeoutExpired:
        log.warning("Thumbnail extraction timed out for %s (continuing upload without thumbnail)", video_path.name)
        out_jpg.unlink(missing_ok=True)
        return False
    except Exception as exc:
        log.warning("Thumbnail extraction skipped for %s: %s", video_path.name, exc)
        out_jpg.unlink(missing_ok=True)
        return False
