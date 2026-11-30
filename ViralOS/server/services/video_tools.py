"""FFmpeg video pre-flight inspection & automatic thumbnail generator."""
import json
import shutil
import subprocess
from pathlib import Path
from typing import Dict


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
            capture_output=True, text=True, timeout=20, check=False,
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
    except Exception:
        return {"width": 0, "height": 0, "duration_sec": 0.0, "has_audio": True}


def extract_thumbnail(video_path: Path, out_jpg: Path) -> bool:
    """Extract a crisp vertical preview thumbnail at t=3s for the dashboard."""
    if not shutil.which("ffmpeg") or not video_path.exists():
        return False
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    try:
        r = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y", "-ss", "3", "-i", str(video_path),
                "-frames:v", "1", "-vf", "scale=270:-2", str(out_jpg),
            ],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=25, check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        # A stuck or missing ffmpeg must not fail the whole publish job; the thumbnail is optional.
        return False
    return r.returncode == 0 and out_jpg.exists()
