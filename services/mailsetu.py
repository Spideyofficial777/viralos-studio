"""MailSetu REST API v1 client: supports both server-default and per-user custom MailSetu credentials."""
import html as html_lib
import logging
import os
from typing import Dict, List, Optional

import requests

log = logging.getLogger("viralos.mailsetu")


def _normalize_base_url(raw: str) -> str:
    url = (raw or "").strip().rstrip("/")
    for suffix in ("/v1/emails/send", "/v1/emails", "/v1"):
        if url.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
            break
    return url or "https://equivalent-alisa-spideyofficial777-c749c4c7.apps.mistral.run"


class MailSetuClient:
    def __init__(self, overrides: Optional[Dict[str, str]] = None):
        ov = overrides or {}
        base_raw = ov.get("mailsetu_base_url") or os.getenv(
            "MAILSETU_BASE_URL",
            "https://equivalent-alisa-spideyofficial777-c749c4c7.apps.mistral.run",
        )
        self.base_url = _normalize_base_url(base_raw)
        self.api_key = (ov.get("mailsetu_api_key") or os.getenv("MAILSETU_API_KEY", "") or "").strip()
        raw_smtp = (ov.get("mailsetu_smtp_id") or os.getenv("MAILSETU_SMTP_ID", "1") or "1").strip()
        try:
            self.smtp_id = int(raw_smtp)
        except ValueError:
            self.smtp_id = 1
        self.sender = (ov.get("mailsetu_from") or os.getenv("MAILSETU_FROM", "") or "").strip()
        self.default_to = (ov.get("notify_email_to") or os.getenv("NOTIFY_EMAIL_TO", "") or "").strip()

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.sender)

    def send(self, subject: str, text_body: str, html_body: str,
             recipients: Optional[List[str]] = None) -> Optional[Dict]:
        to_list = recipients or [e.strip() for e in self.default_to.split(",") if e.strip()]
        if not (self.api_key and self.sender and to_list):
            log.info("[MailSetu offline/unconfigured] Would send '%s' to %s", subject, to_list)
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
        endpoint = f"{self.base_url}/v1/emails/send"
        try:
            r = requests.post(endpoint, json=payload, headers=headers, timeout=30)
            if not r.ok:
                detail = ""
                try:
                    body = r.json()
                    detail = body.get("detail") or body.get("error") or body.get("message") or str(body)
                except Exception:
                    detail = (r.text or "").strip()[:240]
                msg = f"MailSetu HTTP {r.status_code}: {detail or r.reason} (check SMTP ID={self.smtp_id} & Sender Email)"
                log.warning("%s [url=%s]", msg, endpoint)
                return {"error": msg, "status_code": r.status_code}
            return r.json()
        except Exception as exc:
            log.warning("MailSetu connection error: %s", exc)
            return {"error": f"MailSetu connection error: {exc}"}

    def send_email_verification(self, email: str, name: str, code: str):
        safe_name = html_lib.escape(name)
        return self.send(
            subject="Verify your ViralOS Studio account",
            text_body=f"Hi {name},\n\nYour ViralOS Studio email verification code is: {code}\nThis code expires in 15 minutes.",
            html_body=(
                f"<div style='font-family:sans-serif;padding:24px;background:#0f172a;color:#f8fafc;border-radius:16px'>"
                f"<h2 style='color:#a78bfa;margin-top:0'>Verify Your Email</h2>"
                f"<p>Hi <b>{safe_name}</b>, use this 6-digit code to activate your ViralOS Studio account:</p>"
                f"<div style='font-size:32px;letter-spacing:8px;font-weight:800;color:#34d399;padding:12px 0'>{code}</div>"
                f"<p style='color:#94a3b8;font-size:12px'>Expires in 15 minutes. If you didn't sign up, ignore this email.</p></div>"
            ),
            recipients=[email],
        )

    def send_admin_otp(self, admin_email: str, admin_name: str, code: str):
        safe_name = html_lib.escape(admin_name)
        return self.send(
            subject="ViralOS Admin Panel OTP Code",
            text_body=f"Admin Login Alert for {admin_name}.\nYour 6-digit Admin Panel OTP is: {code}\nExpires in 5 minutes.",
            html_body=(
                f"<div style='font-family:sans-serif;padding:24px;background:#0f172a;color:#f8fafc;border-radius:16px;border:1px solid #7c3aed'>"
                f"<h2 style='color:#f472b6;margin-top:0'>Admin Panel Security OTP</h2>"
                f"<p>Admin <b>{safe_name}</b> requested access to the ViralOS Admin Dashboard.</p>"
                f"<div style='font-size:34px;letter-spacing:8px;font-weight:800;color:#a78bfa;padding:12px 0'>{code}</div>"
                f"<p style='color:#94a3b8;font-size:12px'>Valid for 5 minutes only. Sent exclusively to the Default Admin Email.</p></div>"
            ),
            recipients=[admin_email],
        )

    def notify_upload_success(self, job_id: str, title: str, yt_url: str, ig_id: str, recipient: Optional[str] = None):
        safe_title = html_lib.escape(title)
        yt_html = f'<a href="{yt_url}">{yt_url}</a>' if yt_url else "Skipped"
        return self.send(
            subject=f"[Live] {title}",
            text_body=f"Uploaded: {title}\nJob: {job_id}\nYouTube Shorts: {yt_url or 'N/A'}\nInstagram Reel ID: {ig_id or 'N/A'}",
            html_body=(
                f"<div style='font-family:sans-serif;padding:16px;background:#0f172a;color:#f8fafc;border-radius:12px'>"
                f"<h2 style='color:#34d399;margin-top:0'>Clip Published Successfully</h2>"
                f"<p><b>Title:</b> {safe_title}<br><b>Job ID:</b> <code>{job_id}</code><br>"
                f"<b>YouTube Shorts:</b> {yt_html}<br><b>Instagram Reel ID:</b> {ig_id or 'Skipped'}</p></div>"
            ),
            recipients=[recipient] if recipient else None,
        )

    def notify_upload_failure(self, job_id: str, title: str, error: str, retry_count: int, max_retries: int, recipient: Optional[str] = None):
        return self.send(
            subject=f"[Upload Failed] {title}",
            text_body=f"Failed: {title} (Job {job_id}, attempt {retry_count}/{max_retries})\nError: {error}",
            html_body=(
                f"<div style='font-family:sans-serif;padding:16px;background:#1f1215;color:#fecdd3;border-radius:12px'>"
                f"<h2 style='color:#fb7185;margin-top:0'>Clip Upload Failed</h2>"
                f"<p><b>Title:</b> {html_lib.escape(title)}<br><b>Attempt:</b> {retry_count}/{max_retries}<br>"
                f"<b>Error:</b> <code>{html_lib.escape(error)}</code></p></div>"
            ),
            recipients=[recipient] if recipient else None,
        )

    def send_daily_digest(self, stats: Dict, recent_jobs: List[Dict], recipient: Optional[str] = None):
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
            recipients=[recipient] if recipient else None,
        )
