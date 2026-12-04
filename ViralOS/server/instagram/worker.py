"""Background queue worker + 5-minute backup comment polling reconciler for Instagram automation."""
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional

from .funnel import FunnelEngine
from .store import InstagramStore

log = logging.getLogger("viralos.instagram.worker")


class InstagramAutomationWorker:
    """Processes durable ig_dm_queue jobs with exponential backoff, rate-limit holds, and backup comment polling."""

    def __init__(
        self,
        store: InstagramStore,
        funnel: FunnelEngine,
        poll_interval_sec: float = 2.0,
        reconcile_interval_sec: float = 300.0,
    ):
        self.store = store
        self.funnel = funnel
        self.poll_interval_sec = poll_interval_sec
        self.reconcile_interval_sec = reconcile_interval_sec
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_reconcile = 0.0

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="ig-automation-worker", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    def _run_loop(self):
        log.info("InstagramAutomationWorker started.")
        while not self._stop_event.is_set():
            try:
                processed = self.process_batch(limit=20)
                now = time.time()
                if now - self._last_reconcile >= self.reconcile_interval_sec:
                    self._last_reconcile = now
                    try:
                        self.reconcile_missed_comments()
                    except Exception as rexc:
                        log.warning("Backup comment polling reconciler error: %s", rexc)
                self.store.update_heartbeat(
                    worker_name="ig_automation_worker",
                    status="running",
                    details={"last_batch_processed": processed},
                )
            except Exception as exc:
                log.warning("Worker loop error: %s", exc)
            self._stop_event.wait(self.poll_interval_sec)

    def process_batch(self, limit: int = 20) -> int:
        jobs = self.store.fetch_due_jobs(limit=limit)
        for job in jobs:
            self.process_one(job)
        return len(jobs)

    def process_one(self, job: Dict[str, Any]) -> Dict[str, Any]:
        qid = job["id"]
        jtype = job["job_type"]
        payload = job.get("payload") or {}
        account_id = int(job.get("account_id") or 0)
        account = self.store.get_account(account_id, include_token=True) if account_id else None
        if not account or not account.get("is_active"):
            self.store.complete_queue_job(qid)
            return {"status": "dropped", "reason": "account_inactive"}

        try:
            if jtype == "comment_event":
                res = self.funnel.handle_comment_event(account, payload)
            elif jtype == "dm_event":
                res = self.funnel.handle_dm_event(account, payload)
            elif jtype == "postback_event":
                res = self.funnel.handle_postback_event(account, payload)
            elif jtype == "read_receipt_fallback":
                res = self.funnel.handle_read_receipt_fallback(account, payload)
            elif jtype == "followup_dm":
                res = self.funnel.handle_followup_dm(account, payload)
            else:
                res = {"status": "ignored", "reason": f"unknown_job_type:{jtype}"}

            if res.get("status") == "hold":
                self.store.hold_queue_job(qid, run_after=float(res.get("run_after") or (time.time() + 120)), reason=res.get("reason", "rate_limited"))
            else:
                self.store.complete_queue_job(qid)
            return res
        except Exception as exc:
            log.warning("Queue job #%s (%s) failed: %s", qid, jtype, exc)
            self.store.retry_or_fail_queue_job(qid, error=str(exc))
            return {"status": "retry_or_failed", "error": str(exc)}

    def reconcile_missed_comments(self) -> int:
        """Backup comment polling every 5 minutes to catch webhooks dropped by Meta."""
        accounts = self.store.list_accounts(active_only=True, include_token=True)
        enqueued = 0
        for acc in accounts:
            if acc.get("is_dm_blocked"):
                continue
            campaigns = self.store.list_campaigns(user_id=acc["user_id"], account_id=acc["id"])
            active_camps = [c for c in campaigns if InstagramStore.compute_schedule_badge(c) == "Active"]
            if not active_camps:
                continue

            client = self.funnel.client_factory(acc)
            media_ids = set()
            has_any_post = False
            for c in active_camps:
                if c.get("trigger_type") == "specific_post" and c.get("target_media_id"):
                    media_ids.add(str(c["target_media_id"]))
                elif c.get("trigger_type") == "any_post":
                    has_any_post = True

            if has_any_post:
                try:
                    for m in client.list_recent_media(limit=5):
                        if m.get("id"):
                            media_ids.add(str(m["id"]))
                except Exception as exc:
                    log.debug("Reconciler list_recent_media failed for account %s: %s", acc["id"], exc)

            for mid in media_ids:
                try:
                    comments = client.list_media_comments(mid, limit=25)
                except Exception as exc:
                    log.debug("Reconciler list_media_comments failed for media %s: %s", mid, exc)
                    continue
                for cm in comments:
                    cid = str(cm.get("id") or "")
                    frm = cm.get("from") or {}
                    fid = str(frm.get("id") or "")
                    if not cid or not fid or fid == str(acc["instagram_id"]):
                        continue
                    # Skip if every active campaign already has a delivery claim for this comment
                    unclaimed = any(
                        self.store.get_delivery_claim(c["id"], cid) is None
                        for c in active_camps
                    )
                    if not unclaimed:
                        continue
                    self.store.enqueue_job(
                        job_type="comment_event",
                        payload={
                            "comment_id": cid,
                            "media_id": mid,
                            "text": cm.get("text") or "",
                            "from_id": fid,
                            "from_username": frm.get("username") or "",
                            "source": "reconciler",
                        },
                        user_id=acc["user_id"],
                        account_id=acc["id"],
                    )
                    enqueued += 1
        return enqueued
