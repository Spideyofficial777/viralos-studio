"""Automatic disk-storage maintenance for ViralOS Studio (ideal for 500 MB hosts).

Keeps container storage lean by:
- Purging any legacy/ephemeral `gem_backups` and `gem_tmp` directories
- Removing stale temporary media/upload files older than `max_media_age_sec`
- Capping `data/thumbs/` so old video thumbnails never pile up
- Pruning old `activity_logs` rows in SQLite and optionally running VACUUM
"""
from __future__ import annotations

import logging
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Dict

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
