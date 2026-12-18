"""Automatic disk-storage maintenance for ViralOS Studio (ideal for 500 MB hosts).

Keeps container storage lean by:
- Purging any legacy/ephemeral `gem_backups` and `gem_tmp` directories
- Removing stale temporary media/upload files older than `max_media_age_sec`
- Capping `data/thumbs/` so old video thumbnails never pile up
- Pruning old `activity_logs` rows in SQLite and optionally running VACUUM
"""
from __future__ import annotations

import os

import logging
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict

log = logging.getLogger("viralos.gem.cleanup")


class StorageCleaner:
    """Safe, non-raising disk and SQLite cleanup helper."""

    def __init__(self, data_dir: Path, db_path: Path):
        self.data_dir = Path(data_dir)
        self.db_path = Path(db_path)

    def purge_ephemeral_dirs(self) -> int:
        """Delete any leftover files in `gem_backups` and `gem_tmp`."""
        removed = 0
        for rel in ("gem_backups", "gem_tmp"):
            target = self.data_dir / rel
            if not target.exists():
                continue
            try:
                for item in target.rglob("*"):
                    if item.is_file():
                        item.unlink(missing_ok=True)
                        removed += 1
                shutil.rmtree(target, ignore_errors=True)
            except Exception as exc:
                log.warning("Cleanup warning for %s: %s", rel, exc)
        return removed

    def cleanup_stale_media(self, max_age_sec: int = 3600, max_thumbs: int = 30) -> Dict[str, int]:
        """Remove stale orphaned files in `media/` and `uploads/`, and cap `thumbs/`."""
        now = time.time()
        deleted_media = 0
        deleted_thumbs = 0

        for rel in ("media", "uploads"):
            folder = self.data_dir / rel
            if not folder.exists():
                continue
            for item in folder.iterdir():
                if not item.is_file():
                    continue
                try:
                    age = now - item.stat().st_mtime
                    if age >= max_age_sec:
                        item.unlink(missing_ok=True)
                        deleted_media += 1
                except Exception:
                    pass

        thumbs_dir = self.data_dir / "thumbs"
        if thumbs_dir.exists():
            try:
                thumb_files = [p for p in thumbs_dir.iterdir() if p.is_file()]
                thumb_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                for old_thumb in thumb_files[max(0, int(max_thumbs)):]:
                    try:
                        old_thumb.unlink(missing_ok=True)
                        deleted_thumbs += 1
                    except Exception:
                        pass
            except Exception:
                pass

        return {"deleted_media": deleted_media, "deleted_thumbs": deleted_thumbs}

    def prune_old_logs(self, max_age_days: int = 7, vacuum: bool = False) -> int:
        """Delete activity_logs older than `max_age_days` and optionally VACUUM SQLite."""
        if not self.db_path.exists():
            return 0
        cutoff = time.time() - (max(1, int(max_age_days)) * 86400)
        pruned = 0
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=15)
            try:
                cur = conn.execute("DELETE FROM activity_logs WHERE created_at < ?", (cutoff,))
                pruned = int(cur.rowcount or 0)
                conn.commit()
                if vacuum and pruned > 0:
                    conn.execute("VACUUM")
            finally:
                conn.close()
        except Exception as exc:
            log.warning("SQLite log prune warning: %s", exc)
        return pruned

    def run_maintenance(
        self,
        *,
        max_media_age_sec: int = 3600,
        max_thumbs: int = 30,
        max_log_days: int = 7,
        vacuum: bool = False,
    ) -> Dict[str, int]:
        """Run all storage cleanup steps safely without raising."""
        ephemeral = self.purge_ephemeral_dirs()
        media_stats = self.cleanup_stale_media(max_age_sec=max_media_age_sec, max_thumbs=max_thumbs)
        pruned_logs = self.prune_old_logs(max_age_days=max_log_days, vacuum=vacuum)
        return {
            "ephemeral_removed": ephemeral,
            "deleted_media": media_stats["deleted_media"],
            "deleted_thumbs": media_stats["deleted_thumbs"],
            "pruned_logs": pruned_logs,
        }

    def purge_pip_cache(self) -> int:
        """Delete pip cache directories (~/.cache/pip or /home/container/.cache/pip) to reclaim disk space."""
        removed = 0
        candidates = [
            Path.home() / ".cache" / "pip",
            Path("/home/container/.cache/pip"),
        ]
        seen = set()
        for target in candidates:
            try:
                resolved = str(target.resolve())
            except Exception:
                resolved = str(target)
            if resolved in seen or not target.exists():
                continue
            seen.add(resolved)
            try:
                for item in target.rglob("*"):
                    if item.is_file():
                        item.unlink(missing_ok=True)
                        removed += 1
                shutil.rmtree(target, ignore_errors=True)
            except Exception as exc:
                log.warning("pip cache cleanup warning (%s): %s", target, exc)
        return removed

    @staticmethod
    def _dir_size_bytes(path: Path) -> int:
        if not path.exists():
            return 0
        total = 0
        try:
            for item in path.rglob("*"):
                if item.is_file():
                    try:
                        total += item.stat().st_size
                    except OSError:
                        pass
        except Exception:
            pass
        return total

    def disk_usage_snapshot(self, limit_mb: float = 0.0) -> Dict[str, Any]:
        """Return disk usage metrics (MB, percent, status) for the container/data directory."""
        env_limit = 0.0
        try:
            env_limit = float(os.getenv("VIRALOS_DISK_LIMIT_MB", "0") or 0)
        except ValueError:
            env_limit = 0.0
        effective_limit_mb = float(limit_mb or 0) or env_limit

        fs_total_mb = 0.0
        fs_used_mb = 0.0
        fs_free_mb = 0.0
        try:
            usage = shutil.disk_usage(str(self.data_dir if self.data_dir.exists() else Path(".")))
            fs_total_mb = usage.total / (1024 * 1024)
            fs_used_mb = usage.used / (1024 * 1024)
            fs_free_mb = usage.free / (1024 * 1024)
        except Exception:
            pass

        data_mb = self._dir_size_bytes(self.data_dir) / (1024 * 1024)
        media_mb = self._dir_size_bytes(self.data_dir / "media") / (1024 * 1024)
        uploads_mb = self._dir_size_bytes(self.data_dir / "uploads") / (1024 * 1024)
        thumbs_mb = self._dir_size_bytes(self.data_dir / "thumbs") / (1024 * 1024)
        db_mb = (self.db_path.stat().st_size / (1024 * 1024)) if self.db_path.exists() else 0.0

        if effective_limit_mb > 0:
            # Measure workspace root size against configured container quota (e.g. 500 MB on bot-hosting)
            app_root = self.data_dir.parent
            used_mb = self._dir_size_bytes(app_root) / (1024 * 1024)
            total_mb = effective_limit_mb
            free_mb = max(0.0, total_mb - used_mb)
            used_pct = min(100.0, (used_mb / total_mb) * 100.0) if total_mb > 0 else 0.0
        else:
            total_mb = fs_total_mb
            used_mb = fs_used_mb
            free_mb = fs_free_mb
            used_pct = min(100.0, (used_mb / total_mb) * 100.0) if total_mb > 0 else 0.0

        status = "ok"
        if used_pct >= 88.0 or (total_mb > 0 and free_mb < 50.0):
            status = "critical"
        elif used_pct >= 80.0 or (total_mb > 0 and free_mb < 90.0):
            status = "warning"

        return {
            "total_mb": round(total_mb, 1),
            "used_mb": round(used_mb, 1),
            "free_mb": round(free_mb, 1),
            "used_pct": round(used_pct, 1),
            "status": status,
            "breakdown_mb": {
                "data": round(data_mb, 2),
                "media": round(media_mb, 2),
                "uploads": round(uploads_mb, 2),
                "thumbs": round(thumbs_mb, 2),
                "database": round(db_mb, 2),
            },
        }

    def run_disk_guard(
        self,
        *,
        warn_pct: float = 80.0,
        critical_pct: float = 88.0,
        min_free_mb: float = 80.0,
        limit_mb: float = 0.0,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Automatically reclaim disk space when storage approaches quota (or when forced)."""
        before = self.disk_usage_snapshot(limit_mb=limit_mb)
        needs_clean = (
            force
            or before["used_pct"] >= warn_pct
            or (before["total_mb"] > 0 and before["free_mb"] < min_free_mb)
        )
        if not needs_clean:
            return {"action_taken": False, "before": before, "after": before, "cleaned": {}}

        is_critical = force or before["used_pct"] >= critical_pct or (before["total_mb"] > 0 and before["free_mb"] < 50.0)
        pip_removed = self.purge_pip_cache()
        maint = self.run_maintenance(
            max_media_age_sec=600 if is_critical else 1800,
            max_thumbs=20 if is_critical else 30,
            max_log_days=5 if is_critical else 7,
            vacuum=True,
        )
        maint["pip_cache_files"] = pip_removed
        after = self.disk_usage_snapshot(limit_mb=limit_mb)
        return {
            "action_taken": True,
            "before": before,
            "after": after,
            "cleaned": maint,
        }
