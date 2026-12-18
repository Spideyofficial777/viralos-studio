"""Tests for all 6 ViralOS Growth & Health features."""
from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

from ViralOS.gem.cleanup import StorageCleaner
from ViralOS.server.growth.service import GrowthService
from ViralOS.server.instagram.store import InstagramStore
from ViralOS.server.services.db import Database
from ViralOS.server.services.uploaders import CloudUploaders


class DummyMail:
    def __init__(self):
        self.alerts = []
        self.digests = []

    def configured(self):
        return True

    def send_health_alert(self, alerts, disk_info=None, recipient=None):
        self.alerts.append((alerts, disk_info, recipient))
        return {"ok": True}

    def send_daily_digest(self, stats, recent_jobs, recipient=None, growth_summary=None):
        self.digests.append((stats, recent_jobs, recipient, growth_summary))
        return {"ok": True}


def _make_growth(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "viralos.db"
    db = Database(db_path)
    ig_store = InstagramStore(db_path)
    cleaner = StorageCleaner(data_dir, db_path)
    mail = DummyMail()
    up = SimpleNamespace(instagram_ready=True, youtube_ready=True)
    user = db.ensure_default_admin("owner@example.com", "StrongPass123!", name="Spidey")
    svc = GrowthService(
        db=db,
        ig_store=ig_store,
        storage_cleaner=cleaner,
        data_dir=data_dir,
        get_user_uploaders=lambda _uid: up,
        get_user_mailsetu=lambda _uid: mail,
    )
    return svc, db, ig_store, cleaner, mail, int(user["id"])


def test_disk_guard_and_health_alerts(tmp_path: Path):
    svc, db, ig_store, cleaner, mail, uid = _make_growth(tmp_path)

    # Create an expiring Instagram account (expires in 2 days)
    ig_store.upsert_account(
        user_id=uid,
        instagram_id="17841400999",
        access_token="tok_xyz",
        username="spideyxofficial777",
        token_expires_at=time.time() + (2 * 86400),
    )
    # Create an old YouTube cookies file (20 days old)
    ck = svc.data_dir / f"yt_cookies_{uid}.txt"
    ck.write_text("# Netscape HTTP Cookie File\n")
    old_ts = time.time() - (20 * 86400)
    os.utime(ck, (old_ts, old_ts))

    report = svc.get_health_report(uid)
    assert report["overall"] in ("warning", "critical")
    assert len(report["expiring_ig_accounts"]) == 1
    assert report["yt_cookies"]["status"] == "warning"
    assert any("token expires" in a for a in report["alerts"])
    assert any("cookies" in a.lower() for a in report["alerts"])

    # Trigger health alert email once, verify 24h throttle
    res1 = svc.maybe_run_health_alerts(uid)
    assert res1["email_sent"] is True
    assert len(mail.alerts) == 1
    res2 = svc.maybe_run_health_alerts(uid)
    assert res2["email_sent"] is False
    assert len(mail.alerts) == 1

    # Forced disk clean returns before/after metrics
    clean_res = cleaner.run_disk_guard(limit_mb=500, force=True)
    assert clean_res["action_taken"] is True
    assert "after" in clean_res


def test_smart_peak_scheduler_avoids_clash(tmp_path: Path):
    svc, db, _, _, _, uid = _make_growth(tmp_path)
    rec = svc.recommend_peak_slots(uid, tz_offset_min=330)
    assert rec["source"] == "default_ist_peaks"
    assert len(rec["peak_slots"]) == 3
    slot1 = rec["next_slot_ts"]
    assert slot1 > time.time()

    # Occupy slot1 with a scheduled job; next smart slot must move forward by >= 1h
    db.create_job({
        "job_id": "sched_1",
        "user_id": uid,
        "source_key": "drive:s1",
        "title": "Clip 1",
        "status": "scheduled",
        "scheduled_for": slot1,
    })
    slot2 = svc.compute_next_smart_slot(uid, min_gap_sec=3600, tz_offset_min=330)
    assert abs(slot2 - slot1) >= 3600


def test_youtube_video_id_extraction():
    assert CloudUploaders.extract_youtube_video_id("https://youtube.com/shorts/AbCdEf12345?feature=share") == "AbCdEf12345"
    assert CloudUploaders.extract_youtube_video_id("https://www.youtube.com/watch?v=XyZ98765432&t=5s") == "XyZ98765432"
    assert CloudUploaders.extract_youtube_video_id("https://youtu.be/QwErTy11111") == "QwErTy11111"


def test_winners_crosspost_evergreen_and_hooks(tmp_path: Path):
    svc, db, _, _, _, uid = _make_growth(tmp_path)

    # YT-only published clip (cross-post candidate) + old evergreen clip
    db.create_job({
        "job_id": "yt_only_1",
        "user_id": uid,
        "source_key": "drive:yt1",
        "title": "Insane 1v4 Clutch! #bgmi #shorts",
        "ig_caption": "Clutch #bgmi #gaming",
        "source_type": "drive",
        "source_ref": "file_yt1",
        "platforms": ["youtube"],
        "status": "done",
    })
    db.update_job("yt_only_1", youtube_url="https://youtube.com/shorts/vid111")

    # Make it 40 days old so it also qualifies for evergreen repost
    with db._conn() as conn:
        conn.execute("UPDATE jobs SET created_at = ? WHERE job_id = ?", (time.time() - 40 * 86400, "yt_only_1"))

    cp = svc.find_crosspost_candidates(uid)
    assert len(cp) == 1 and cp[0]["missing_platform"] == "instagram"

    eg = svc.find_evergreen_repost_candidates(uid, min_age_days=30)
    assert len(eg) == 1 and eg[0]["job_id"] == "yt_only_1"

    repost = svc.trigger_evergreen_repost(uid, "yt_only_1", new_title="Re-Upload: 1v4 Clutch!")
    assert repost["status"] == "scheduled"
    assert db.get_job(repost["job_id"], user_id=uid) is not None

    # Hook insights
    hooks = svc.compute_hook_insights(uid)
    assert hooks["total_analyzed_clips"] >= 1
    assert any(t["tag"] == "#bgmi" for t in hooks["top_hashtags"])

    # Auto crosspost winners
    cp_res = svc.run_auto_crosspost_winners(uid, max_per_run=2)
    assert cp_res["count"] == 1


def test_daily_digest_and_settings(tmp_path: Path):
    svc, db, _, _, mail, uid = _make_growth(tmp_path)
    saved = svc.save_settings(uid, {
        "smart_peak_scheduling": True,
        "yt_auto_comment_enabled": True,
        "yt_auto_comment_text": "Comment PART 2!",
        "daily_digest_enabled": True,
        "disk_limit_mb": 500,
    })
    assert saved["smart_peak_scheduling"] is True
    assert saved["yt_auto_comment_text"] == "Comment PART 2!"

    res = svc.maybe_send_daily_digest(uid, force=False)
    assert res["sent"] is True
    assert len(mail.digests) == 1
    # Cooldown prevents duplicate send within 24h
    res2 = svc.maybe_send_daily_digest(uid, force=False)
    assert res2["sent"] is False and res2["reason"] == "cooldown"
