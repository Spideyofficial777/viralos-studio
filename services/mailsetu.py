"""MailSetu REST API v1 client (single send + daily digest summary)."""
import html as html_lib
import logging
import os
from typing import Dict, List, Optional

import requests

log = logging.getLogger("viralos.mailsetu")


class MailSetuClient:
    def __init__(self):
        self.base_url = os.getenv(
            "MAILSETU_BASE_URL",
            "https://equivalent-alisa-spideyofficial777-c749c4c7.apps.mistral.run",
        ).rstrip("/")
        self.api_key = os.getenv("MAILSETU_API_KEY", "")
        self.smtp_id = int(os.getenv("MAILSETU_SMTP_ID", "1"))
        self.sender = os.getenv("MAILSETU_FROM", "")
        self.default_to = os.getenv("NOTIFY_EMAIL_TO", "")

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.sender and self.default_to)

    def send(self, subject: str, text_body: str, html_body: str,
             recipients: Optional[List[str]] = None) -> Optional[Dict]:
        to_list = recipients or [e.strip() for e in self.default_to.split(",") if e.strip()]
        if not (self.api_key and self.sender and to_list):
            return None
        payload = {
            "smtp_id": self.smtp_id,
            "from": self.sender,
            "to": to_list,
            "subject": subject[:998],
            "text": text_body,
            "html": html_body,
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        try:
            r = requests.post(f"{self.base_url}/v1/emails/send", json=payload, headers=headers, timeout=30)
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            log.warning("MailSetu error: %s", exc)
            return {"error": str(exc)}

    def notify_upload_success(self, job_id: str, title: str, yt_url: str, ig_id: str):
        safe_title = html_lib.escape(title)
        yt_html = f'<a href="{yt_url}">{yt_url}</a>' if yt_url else "Skipped"
        return self.send(
            subject=f"[Live] {title}",
            text_body=f"Uploaded: {title}\nJob: {job_id}\nYouTube Shorts: {yt_url or 'N/A'}\nInstagram Reel ID: {ig_id or 'N/A'}",
            html_body=(
                f"<div style='font-family:sans-serif;padding:16px;background:#0f172a;color:#f8fafc;border-radius:12px'>"
                f"<h2 style='color:#34d399;margin-top:0'>Clip Published Successfully</h2>"
                f"<p><b>Title:</b> {safe_title}<br>"
                f"<b>Job ID:</b> <code>{job_id}</code><br>"
                f"<b>YouTube Shorts:</b> {yt_html}<br>"
                f"<b>Instagram Reel ID:</b> {ig_id or 'Skipped'}</p></div>"
            ),
        )

    def notify_upload_failure(self, job_id: str, title: str, error: str, retry_count: int, max_retries: int):
        return self.send(
            subject=f"[Upload Failed] {title}",
            text_body=f"Failed: {title} (Job {job_id}, attempt {retry_count}/{max_retries})\nError: {error}",
            html_body=(
                f"<div style='font-family:sans-serif;padding:16px;background:#1f1215;color:#fecdd3;border-radius:12px'>"
                f"<h2 style='color:#fb7185;margin-top:0'>Clip Upload Failed</h2>"
                f"<p><b>Title:</b> {html_lib.escape(title)}<br>"
                f"<b>Attempt:</b> {retry_count}/{max_retries}<br>"
                f"<b>Error:</b> <code>{html_lib.escape(error)}</code></p></div>"
            ),
        )

    def send_daily_digest(self, stats: Dict, recent_jobs: List[Dict]):
        rows_html = "".join(
            f"<tr><td style='padding:6px 8px;border-bottom:1px solid #334155'>{html_lib.escape(j['title'])}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #334155'>{j['status']}</td>"
            f"<td style='padding:6px 8px;border-bottom:1px solid #334155'>{j.get('youtube_url') or '-'}</td></tr>"
            for j in recent_jobs[:10]
        )
        return self.send(
            subject=f"[Daily Report] {stats['today_done']}/{stats['daily_goal']} Clips Published",
            text_body=f"Daily ViralOS Summary: {stats['today_done']} uploaded today, {stats['success_rate']}% success rate.",
            html_body=(
                f"<div style='font-family:sans-serif;padding:16px;background:#0f172a;color:#f8fafc;border-radius:12px'>"
                f"<h2 style='color:#a78bfa;margin-top:0'>ViralOS Daily Digest</h2>"
                f"<p>Today's Clips: <b>{stats['today_done']} / {stats['daily_goal']}</b> · "
                f"Total Published: <b>{stats['done']}</b> · Success Rate: <b>{stats['success_rate']}%</b></p>"
                f"<table style='width:100%;border-collapse:collapse;font-size:13px'>{rows_html}</table></div>"
            ),
        )
