"""Lightweight background worker checking Opening DM auto-fallbacks and polling Instagram comments."""
from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from ViralOS.server.campaigns.service import CampaignService

log = logging.getLogger("viralos.campaigns.worker")


class CampaignFallbackWorker:
    """Periodic daemon checking Opening DM read fallbacks and polling active campaigns for missed comments."""

    def __init__(
        self,
        service: CampaignService,
        poll_interval_sec: float = 30.0,
        comment_poll_interval_sec: float = 60.0,
    ):
        self.service = service
        self.poll_interval_sec = max(5.0, float(poll_interval_sec))
        self.comment_poll_interval_sec = max(15.0, float(comment_poll_interval_sec))
        self._last_comment_poll_ts = 0.0
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="CampaignFallbackWorker",
            daemon=True,
        )
        self._thread.start()
        log.info(
            "CampaignFallbackWorker started (fallback_interval=%.0fs, comment_poll_interval=%.0fs).",
            self.poll_interval_sec,
            self.comment_poll_interval_sec,
        )

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                count = self.service.process_due_opening_fallbacks()
                if count:
                    log.info("CampaignFallbackWorker advanced %d Opening DM fallback(s).", count)
            except Exception as exc:
                log.warning("CampaignFallbackWorker fallback tick error: %s", exc)

            now = time.time()
            if now - self._last_comment_poll_ts >= self.comment_poll_interval_sec:
                self._last_comment_poll_ts = now
                try:
                    poll_res = self.service.poll_active_campaigns(max_sends_per_campaign=10)
                    if poll_res.get("sent") or poll_res.get("buffered"):
                        log.info(
                            "CampaignFallbackWorker comment poll: campaigns=%d scanned=%d sent=%d buffered=%d failed=%d",
                            poll_res.get("campaigns", 0),
                            poll_res.get("scanned", 0),
                            poll_res.get("sent", 0),
                            poll_res.get("buffered", 0),
                            poll_res.get("failed", 0),
                        )
                except Exception as exc:
                    log.warning("CampaignFallbackWorker comment poll error: %s", exc)

            self._stop_event.wait(self.poll_interval_sec)
