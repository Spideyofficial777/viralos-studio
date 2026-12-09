"""Background queue worker + 5-minute backup comment polling reconciler for Instagram automation (GramSetu-aligned)."""
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .funnel import FunnelEngine, campaign_matches_comment
from .meta_api import RateLimitError, TokenExpiredError, refresh_long_lived_token
from .store import InstagramStore

log = logging.getLogger("viralos.instagram.worker")


def _comment_poll_lookback_hours() -> int:
    try:
        return max(1, int(os.getenv("COMMENT_POLL_LOOKBACK_HOURS", "72")))
    except ValueError:
        return 72


def _comment_poll_max_per_sweep() -> int:
    try:
        return max(1, int(os.getenv("COMMENT_POLL_MAX_PER_SWEEP", "30")))
    except ValueError:
        return 30


def _parse_comment_timestamp(ts_str: Optional[str]) -> Optional[float]:
    if not ts_str:
        return None
    try:
        s = str(ts_str).strip()
        if s.endswith("+0000"):
            s = s[:-5] + "+00:00"
        elif s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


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
        self._last_token_refresh = 0.0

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
                        self.attach_pending_next_reels()
                    except Exception as nexc:
                        log.warning("Auto-detect next Reel poller error: %s", nexc)
                    try:
                        self.reconcile_missed_comments()
                    except Exception as rexc:
                        log.warning("Backup comment polling reconciler error: %s", rexc)
                if now - self._last_token_refresh >= 21600.0:
                    self._last_token_refresh = now
                    try:
                        self.refresh_expiring_tokens()
                    except Exception as texc:
                        log.warning("Token refresh check error: %s", texc)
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
            elif jtype == "read_receipt_event":
                res = self.funnel.handle_read_receipt_event(account, payload)
            elif jtype == "read_receipt_fallback":
                res = self.funnel.handle_read_receipt_fallback(account, payload)
            elif jtype == "followup_dm":
                res = self.funnel.handle_followup_dm(account, payload)
            elif jtype == "non_clicker_reminder":
                res = self.funnel.handle_non_clicker_reminder(account, payload)
            else:
                res = {"status": "ignored", "reason": f"unknown_job_type:{jtype}"}

            if res.get("status") == "hold":
                self.store.hold_queue_job(
                    qid,
                    run_after=float(res.get("run_after") or (time.time() + 120)),
                    reason=res.get("reason", "rate_limited"),
                )
            else:
                self.store.complete_queue_job(qid)
            return res
        except TokenExpiredError as exc:
            # Never burn retries on an expired/revoked token (code 190)
            log.warning("Queue job #%s (%s) stopped: Meta token expired: %s", qid, jtype, exc)
            self.store.fail_queue_job(qid, error=str(exc))
            return {"status": "failed_token_expired", "error": str(exc)}
        except RateLimitError as exc:
            until_ts = time.time() + 900
            self.store.set_account_dm_block(account["id"], until_ts, reason=f"Meta rate limit (code={exc.code})")
            self.store.hold_queue_job(qid, run_after=until_ts, reason=str(exc))
            return {"status": "hold", "run_after": until_ts, "reason": str(exc)}
        except Exception as exc:
            log.warning("Queue job #%s (%s) failed: %s", qid, jtype, exc)
            self.store.retry_or_fail_queue_job(qid, error=str(exc))
            return {"status": "retry_or_failed", "error": str(exc)}

    def attach_pending_next_reels(self) -> int:
        """GramSetu-aligned auto-detection: bind active 'next_reel' campaigns to the earliest Reel published after campaign creation."""
        accounts = self.store.list_accounts(active_only=True, include_token=True)
        bound_total = 0

        for acc in accounts:
            campaigns = self.store.list_campaigns(user_id=acc["user_id"], account_id=acc["id"])
            pending = [
                c for c in campaigns
                if c.get("trigger_type") == "next_reel" and c.get("status") == "active"
            ]
            if not pending:
                continue

            client = self.funnel.client_factory(acc)
            try:
                media_items = client.list_recent_media(limit=25)
            except Exception as exc:
                log.debug("attach_pending_next_reels list_recent_media failed for account %s: %s", acc["id"], exc)
                continue

            reels = []
            for m in media_items:
                if (m.get("media_product_type") or "").upper() != "REELS":
                    continue
                ts = _parse_comment_timestamp(m.get("timestamp"))
                if ts is None:
                    continue
                reels.append((ts, m))
            reels.sort(key=lambda pair: pair[0])

            for camp in pending:
                created_at = float(camp.get("created_at") or 0.0)
                match = next((m for ts, m in reels if ts > created_at), None)
                if not match or not match.get("id"):
                    continue
                if self.store.bind_next_reel_campaign(camp["id"], str(match["id"]), match.get("caption") or ""):
                    bound_total += 1
                    log.info("Auto-attached campaign #%s to new Reel %s", camp["id"], match["id"])

        return bound_total

    def reconcile_missed_comments(self) -> int:
        """GramSetu-aligned backup comment polling: 72h lookback, keyword filter, owner-reply check, oldest-first, capped."""
        self.attach_pending_next_reels()
        accounts = self.store.list_accounts(active_only=True, include_token=True)
        since_ts = time.time() - (_comment_poll_lookback_hours() * 3600)
        max_per_sweep = _comment_poll_max_per_sweep()
        enqueued_total = 0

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
                    for m in client.list_recent_media(limit=10):
                        if m.get("id"):
                            media_ids.add(str(m["id"]))
                except Exception as exc:
                    log.debug("Reconciler list_recent_media failed for account %s: %s", acc["id"], exc)

            acc_enqueued = 0
            for mid in media_ids:
                if acc_enqueued >= max_per_sweep:
                    break
                try:
                    comments = client.list_media_comments(mid, limit=50)
                except Exception as exc:
                    log.debug("Reconciler list_media_comments failed for media %s: %s", mid, exc)
                    continue

                candidates: List[Dict[str, Any]] = []
                for cm in comments:
                    cid = str(cm.get("id") or "")
                    frm = cm.get("from") or {}
                    fid = str(frm.get("id") or "")
                    text = cm.get("text") or ""
                    if not cid or not fid or fid == str(acc["instagram_id"]):
                        continue

                    # 1. Respect 72h lookback window (older comments fail Meta's private-reply window)
                    cm_ts = _parse_comment_timestamp(cm.get("timestamp"))
                    if cm_ts is not None and cm_ts < since_ts:
                        continue

                    # 2. Skip if the account owner already replied to this comment on Instagram
                    replies_data = ((cm.get("replies") or {}).get("data")) or []
                    if any(str((r.get("from") or {}).get("id") or "") == str(acc["instagram_id"]) for r in replies_data):
                        continue

                    # 3. Only enqueue if at least one active campaign matches AND hasn't claimed this comment
                    matching_unclaimed = [
                        c for c in active_camps
                        if campaign_matches_comment(c, mid, text)
                        and self.store.get_delivery_claim(c["id"], cid) is None
                    ]
                    if not matching_unclaimed:
                        continue

                    candidates.append({
                        "comment_id": cid,
                        "media_id": mid,
                        "text": text,
                        "from_id": fid,
                        "from_username": frm.get("username") or "",
                        "timestamp": cm_ts or 0.0,
                    })

                # Oldest first so earliest commenters are answered first, capped per sweep
                candidates.sort(key=lambda item: item["timestamp"])
                remaining = max(0, max_per_sweep - acc_enqueued)
                for item in candidates[:remaining]:
                    self.store.enqueue_job(
                        job_type="comment_event",
                        payload={
                            "comment_id": item["comment_id"],
                            "media_id": item["media_id"],
                            "text": item["text"],
                            "from_id": item["from_id"],
                            "from_username": item["from_username"],
                            "source": "reconciler",
                        },
                        user_id=acc["user_id"],
                        account_id=acc["id"],
                    )
                    acc_enqueued += 1
                    enqueued_total += 1
        return enqueued_total


    def refresh_expiring_tokens(self, days_before_expiry: int = 10, token_refresher=None) -> int:
        """GramSetu-aligned auto-refresh: renew INSTAGRAM login tokens expiring within 10 days."""
        refresher = token_refresher or refresh_long_lived_token
        expiring = self.store.list_accounts_expiring_soon(days_before_expiry=days_before_expiry)
        refreshed_count = 0
        for acc in expiring:
            tok = (acc.get("access_token") or "").strip()
            if not tok:
                continue
            try:
                res = refresher(tok)
                self.store.update_account_token(
                    account_id=acc["id"],
                    access_token=res["access_token"],
                    token_expires_at=res.get("token_expires_at"),
                )
                refreshed_count += 1
                log.info("Auto-refreshed Instagram token for @%s", acc.get("username") or acc["instagram_id"])
            except Exception as exc:
                log.warning("Token refresh failed for @%s: %s", acc.get("username") or acc["instagram_id"], exc)
        return refreshed_count
