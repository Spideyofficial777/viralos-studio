"""Lightweight background worker checking Opening DM 5-minute read auto-fallbacks."""
from __future__ import annotations

import logging
import threading
from typing import Optional

from ViralOS.server.campaigns.service import CampaignService

log = logging.getLogger("viralos.campaigns.worker")


class CampaignFallbackWorker:
    """Periodic daemon checking OPENING_SENT rows where opening_read_at + fallback_minutes has elapsed."""

    def __init__(self, service: CampaignService, poll_interval_sec: float = 30.0):
        self.service = service
        self.poll_interval_sec = max(5.0, float(poll_interval_sec))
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
        log.info("CampaignFallbackWorker started (interval=%.0fs).", self.poll_interval_sec)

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
                log.warning("CampaignFallbackWorker tick error: %s", exc)
            self._stop_event.wait(self.poll_interval_sec)
