import time
from pathlib import Path

from ViralOS.server.services.db import Database
from ViralOS.server.instagram.store import InstagramStore


def test_is_source_processed_includes_failed_jobs(tmp_path: Path):
    db = Database(tmp_path / "test.db")
    db.create_job({
        "job_id": "job_fail_1",
        "user_id": 2,
        "source_key": "drive:abc123",
        "title": "Test Clip",
        "status": "failed",
    })
    assert db.is_source_processed(2, "drive:abc123") is True
    assert db.is_source_processed(2, "drive:other999") is False


def test_instagram_store_get_active_account(tmp_path: Path):
    store = InstagramStore(tmp_path / "ig.db")
    assert store.get_active_account(3) is None

    store.upsert_account(
        user_id=3,
        instagram_id="17841400001",
        access_token="secret_tok_123",
        username="spideyxofficial777",
    )
    acc = store.get_active_account(3, include_token=False)
    assert acc is not None
    assert acc["instagram_id"] == "17841400001"
    assert acc["username"] == "spideyxofficial777"
    assert not acc.get("access_token")

    acc_tok = store.get_active_account(3, include_token=True)
    assert acc_tok is not None
    assert acc_tok["access_token"] == "secret_tok_123"


def test_runtime_recovery_reschedules_stuck_jobs(tmp_path: Path):
    db = Database(tmp_path / "recover.db")
    db.create_job({
        "job_id": "stuck_run",
        "user_id": 3,
        "source_key": "drive:stuck1",
        "title": "Interrupted Running Clip",
        "status": "running",
        "max_retries": 3,
    })
    db.create_job({
        "job_id": "stuck_maxed",
        "user_id": 3,
        "source_key": "drive:stuck2",
        "title": "Maxed Clip",
        "status": "running",
        "max_retries": 2,
    })
    db.update_job("stuck_maxed", retry_count=2)

    for _stuck_status in ("running", "queued"):
        for _stuck in db.list_jobs(user_id=None, status_filter=_stuck_status, limit=100):
            _retries = int(_stuck.get("retry_count") or 0)
            _max_r = int(_stuck.get("max_retries") or 3)
            if _retries < _max_r:
                db.update_job(
                    _stuck["job_id"],
                    status="scheduled",
                    scheduled_for=time.time() + 15,
                    retry_count=_retries + 1,
                    error="Resuming upload automatically after server restart...",
                )
            else:
                db.update_job(
                    _stuck["job_id"],
                    status="failed",
                    error="Interrupted by server restart (max retries reached) — tap Post Now to upload.",
                )

    j1 = db.get_job("stuck_run")
    assert j1["status"] == "scheduled"
    assert j1["retry_count"] == 1
    assert j1["scheduled_for"] > time.time()

    j2 = db.get_job("stuck_maxed")
    assert j2["status"] == "failed"
