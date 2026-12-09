"""MailSetu REST API v1 client: clean full-width HTML email templates + per-admin live config."""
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


def _render_email(
    badge: str,
    title: str,
    subtitle: str,
    body_html: str,
    accent: str = "#7c3aed",
    cta_label: str = "",
    cta_url: str = "",
) -> str:
    """Full-width, responsive, non-card HTML email template optimized for Gmail mobile & desktop."""
    cta_block = ""
    if cta_label and cta_url:
        cta_block = (
            f"<div style='margin:28px 0 8px 0'>"
            f"<a href='{cta_url}' style='display:inline-block;background:{accent};color:#ffffff;"
            f"text-decoration:none;font-weight:700;font-size:15px;padding:14px 28px;border-radius:10px'>"
            f"{html_lib.escape(cta_label)}</a></div>"
        )
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'></head>"
        "<body style='margin:0;padding:0;background:#0b1120;color:#f1f5f9;"
        "font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif'>"
        f"<div style='width:100%;background:#0b1120;border-top:4px solid {accent}'>"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='width:100%;border-collapse:collapse'>"
        # Full-width Header Strip
        "<tr><td style='padding:24px 24px 18px 24px;border-bottom:1px solid #1e293b'>"
        "<span style='display:inline-block;background:linear-gradient(135deg,#8b5cf6,#ec4899);color:#fff;"
        "font-weight:800;font-size:13px;padding:6px 10px;border-radius:8px;margin-right:10px;vertical-align:middle'>VO</span>"
        "<span style='font-size:18px;font-weight:800;color:#ffffff;vertical-align:middle'>ViralOS Studio</span>"
        f"<span style='float:right;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:1px;"
        f"color:{accent};padding-top:6px'>{html_lib.escape(badge)}</span>"
        "</td></tr>"
        # Full-width Main Body
        "<tr><td style='padding:32px 24px'>"
        f"<h1 style='margin:0 0 10px 0;font-size:26px;line-height:1.25;font-weight:800;color:#ffffff'>{html_lib.escape(title)}</h1>"
        f"<p style='margin:0 0 24px 0;font-size:15px;line-height:1.6;color:#94a3b8'>{subtitle}</p>"
        f"{body_html}"
        f"{cta_block}"
        "</td></tr>"
        # Full-width Footer
        "<tr><td style='padding:20px 24px;border-top:1px solid #1e293b;font-size:12px;color:#64748b;line-height:1.5'>"
        "Sent automatically by <b style='color:#94a3b8'>ViralOS Studio Pro v3</b> · Shorts &amp; Reels Autopilot.<br>"
        "If you did not request this email, you can safely ignore it."
        "</td></tr>"
        "</table></div></body></html>"
    )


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
        body = (
            "<div style='width:100%;padding:22px 0;border-top:1px solid #1e293b;border-bottom:1px solid #1e293b;margin:16px 0'>"
            "<div style='font-size:12px;text-transform:uppercase;letter-spacing:1.5px;color:#94a3b8;margin-bottom:8px'>Your 6-Digit Verification Code</div>"
            f"<div style='font-family:SFMono-Regular,Consolas,Menlo,monospace;font-size:40px;font-weight:800;letter-spacing:10px;color:#34d399'>{code}</div>"
            "</div>"
            "<p style='font-size:14px;color:#cbd5e1;margin:16px 0 0 0'>This code expires in <b>15 minutes</b>. Enter it on the ViralOS Studio verification page to unlock your creator workspace.</p>"
        )
        return self.send(
            subject=f"{code} is your ViralOS Studio verification code",
            text_body=f"Hi {name},\n\nYour ViralOS Studio email verification code is: {code}\nThis code expires in 15 minutes.",
            html_body=_render_email(
                badge="Email Verification",
                title=f"Welcome to ViralOS, {name}",
                subtitle=f"Hi <b style='color:#e2e8f0'>{safe_name}</b>, use the 6-digit code below to verify your email address and activate your account.",
                body_html=body,
                accent="#10b981",
            ),
            recipients=[email],
        )

    def send_magic_login_link(self, recipient: str, name: str, magic_url: str, otp_code: str = ""):
        safe_name = html_lib.escape(name or "Creator")
        safe_url = html_lib.escape(magic_url)
        otp_block = ""
        if otp_code:
            safe_otp = html_lib.escape(str(otp_code))
            otp_block = (
                "<div style='margin:18px 0;padding:16px;border-radius:12px;background:#0f172a;border:1px solid #1e293b;text-align:center'>"
                "<div style='font-size:11px;text-transform:uppercase;letter-spacing:1.2px;color:#94a3b8;margin-bottom:6px'>Or enter this 6-digit code</div>"
                f"<div style='font-size:30px;font-weight:800;letter-spacing:8px;color:#60a5fa;font-family:monospace'>{safe_otp}</div>"
                "</div>"
            )
        body = (
            f"<p style='font-size:14px;color:#cbd5e1;margin:0 0 12px 0'>Hi <b style='color:#ffffff'>{safe_name}</b>, click the button below to sign in to ViralOS Studio. If you open the link on another device, we'll show your 6-digit verification code.</p>"
            f"{otp_block}"
            f"<p style='font-size:12px;color:#64748b;margin:14px 0 0 0;word-break:break-all'>This link expires in 10 minutes. Direct URL:<br/>{safe_url}</p>"
        )
        text_otp = f"
6-digit verification code: {otp_code}
" if otp_code else ""
        return self.send(
            subject="Sign in to ViralOS Studio",
            text_body=f"Hi {name}, sign in to ViralOS Studio using this link (expires in 10 minutes):

{magic_url}
{text_otp}",
            html_body=_render_email(
                badge="One-Click Sign In",
                title="Sign in to ViralOS Studio",
                subtitle="Use the button below or enter the 6-digit code on your login screen.",
                body_html=body,
                accent="#3b82f6",
                cta_label="Sign in to ViralOS Studio",
                cta_url=magic_url,
            ),
            recipients=[recipient],
        )

    def send_admin_otp(self, admin_email: str, admin_name: str, code: str):
        safe_name = html_lib.escape(admin_name)
        body = (
            "<div style='width:100%;padding:22px 0;border-top:1px solid #3f1d2e;border-bottom:1px solid #3f1d2e;margin:16px 0'>"
            "<div style='font-size:12px;text-transform:uppercase;letter-spacing:1.5px;color:#fda4af;margin-bottom:8px'>One-Time Admin Security Code</div>"
            f"<div style='font-family:SFMono-Regular,Consolas,Menlo,monospace;font-size:42px;font-weight:800;letter-spacing:10px;color:#fb7185'>{code}</div>"
            "</div>"
            "<p style='font-size:14px;color:#cbd5e1;margin:16px 0 0 0'>Valid for <b>5 minutes</b> only. Sent exclusively to your protected Default Admin Email.</p>"
        )
        return self.send(
            subject=f"{code} — ViralOS Admin Panel Security OTP",
            text_body=f"Admin Login Alert for {admin_name}.\nYour 6-digit Admin Panel OTP is: {code}\nExpires in 5 minutes.",
            html_body=_render_email(
                badge="Admin 2FA Security",
                title="Admin Panel Verification",
                subtitle=f"Admin <b style='color:#e2e8f0'>{safe_name}</b> requested access to the ViralOS Platform Control Center.",
                body_html=body,
                accent="#f43f5e",
            ),
            recipients=[admin_email],
        )

    def notify_upload_success(self, job_id: str, title: str, yt_url: str, ig_id: str, recipient: Optional[str] = None):
        safe_title = html_lib.escape(title)
        yt_cell = f"<a href='{yt_url}' style='color:#a78bfa;font-weight:700'>{yt_url}</a>" if yt_url else "<span style='color:#64748b'>Skipped</span>"
        ig_cell = ig_id if ig_id else "<span style='color:#64748b;font-weight:400'>Skipped</span>"
        rows = (
            "<table width='100%' cellpadding='0' cellspacing='0' style='width:100%;border-collapse:collapse;font-size:14px'>"
            f"<tr><td style='padding:10px 0;border-bottom:1px solid #1e293b;color:#94a3b8;width:140px'>Clip Title</td>"
            f"<td style='padding:10px 0;border-bottom:1px solid #1e293b;color:#ffffff;font-weight:700'>{safe_title}</td></tr>"
            f"<tr><td style='padding:10px 0;border-bottom:1px solid #1e293b;color:#94a3b8'>YouTube Shorts</td>"
            f"<td style='padding:10px 0;border-bottom:1px solid #1e293b'>{yt_cell}</td></tr>"
            f"<tr><td style='padding:10px 0;border-bottom:1px solid #1e293b;color:#94a3b8'>Instagram Reel</td>"
            f"<td style='padding:10px 0;border-bottom:1px solid #1e293b;color:#e879f9;font-weight:700'>{ig_cell}</td></tr>"
            f"<tr><td style='padding:10px 0;color:#94a3b8'>Job ID</td>"
            f"<td style='padding:10px 0;font-family:monospace;color:#cbd5e1'>{job_id}</td></tr>"
            "</table>"
        )
        return self.send(
            subject=f"[Live] {title}",
            text_body=f"Uploaded: {title}\nJob: {job_id}\nYouTube Shorts: {yt_url or 'N/A'}\nInstagram Reel ID: {ig_id or 'N/A'}",
            html_body=_render_email(
                badge="Published Live",
                title="Your Clip Is Live!",
                subtitle="ViralOS Studio finished publishing your vertical clip automatically.",
                body_html=rows,
                accent="#10b981",
                cta_label="Watch on YouTube Shorts →" if yt_url else "",
                cta_url=yt_url or "",
            ),
            recipients=[recipient] if recipient else None,
        )

    def notify_upload_failure(self, job_id: str, title: str, error: str, retry_count: int, max_retries: int, recipient: Optional[str] = None):
        body = (
            "<div style='width:100%;padding:16px 0;border-top:1px solid #3f1d2e;border-bottom:1px solid #3f1d2e;font-size:14px'>"
            f"<p style='margin:0 0 8px 0'><b style='color:#94a3b8'>Clip:</b> <span style='color:#ffffff'>{html_lib.escape(title)}</span></p>"
            f"<p style='margin:0 0 8px 0'><b style='color:#94a3b8'>Attempts:</b> {retry_count} / {max_retries}</p>"
            f"<p style='margin:0'><b style='color:#fda4af'>Error:</b> <code style='color:#fecdd3'>{html_lib.escape(error)}</code></p>"
            "</div>"
        )
        return self.send(
            subject=f"[Upload Failed] {title}",
            text_body=f"Failed: {title} (Job {job_id}, attempt {retry_count}/{max_retries})\nError: {error}",
            html_body=_render_email(
                badge="Action Needed",
                title="Clip Upload Needs Retry",
                subtitle="One of your queued clips encountered an error. Open Queue & History to tap Post Now.",
                body_html=body,
                accent="#f43f5e",
            ),
            recipients=[recipient] if recipient else None,
        )

    def send_daily_digest(self, stats: Dict, recent_jobs: List[Dict], recipient: Optional[str] = None):
        row_parts = []
        for j in recent_jobs[:10]:
            yt_u = j.get("youtube_url") or ""
            link_cell = f"<a href='{yt_u}' style='color:#a78bfa'>Watch ↗</a>" if yt_u else "-"
            row_parts.append(
                f"<tr><td style='padding:10px 8px 10px 0;border-bottom:1px solid #1e293b;color:#f1f5f9;font-weight:600'>{html_lib.escape(j['title'])}</td>"
                f"<td style='padding:10px 8px;border-bottom:1px solid #1e293b;color:#34d399;text-transform:uppercase;font-size:11px;font-weight:700'>{j['status']}</td>"
                f"<td style='padding:10px 0 10px 8px;border-bottom:1px solid #1e293b'>{link_cell}</td></tr>"
            )
        rows_html = "".join(row_parts) or "<tr><td colspan='3' style='padding:16px 0;color:#64748b'>No clips recorded yet today.</td></tr>"
        body = (
            "<table width='100%' cellpadding='0' cellspacing='0' style='width:100%;border-collapse:collapse;margin-bottom:22px;border-top:1px solid #1e293b;border-bottom:1px solid #1e293b'>"
            "<tr>"
            f"<td style='padding:16px 8px 16px 0'><div style='font-size:11px;color:#94a3b8;text-transform:uppercase'>Today</div><div style='font-size:24px;font-weight:800;color:#a78bfa'>{stats['today_done']} / {stats['daily_goal']}</div></td>"
            f"<td style='padding:16px 8px'><div style='font-size:11px;color:#94a3b8;text-transform:uppercase'>Total Live</div><div style='font-size:24px;font-weight:800;color:#34d399'>{stats['done']}</div></td>"
            f"<td style='padding:16px 0 16px 8px'><div style='font-size:11px;color:#94a3b8;text-transform:uppercase'>Success Rate</div><div style='font-size:24px;font-weight:800;color:#38bdf8'>{stats['success_rate']}%</div></td>"
            "</tr></table>"
            "<table width='100%' cellpadding='0' cellspacing='0' style='width:100%;border-collapse:collapse;font-size:13px'>"
            "<thead><tr><th align='left' style='padding:8px 8px 8px 0;border-bottom:1px solid #334155;color:#94a3b8'>Clip</th>"
            "<th align='left' style='padding:8px;border-bottom:1px solid #334155;color:#94a3b8'>Status</th>"
            "<th align='left' style='padding:8px 0 8px 8px;border-bottom:1px solid #334155;color:#94a3b8'>Link</th></tr></thead>"
            f"<tbody>{rows_html}</tbody></table>"
        )
        return self.send(
            subject=f"[Daily Report] {stats['today_done']}/{stats['daily_goal']} Clips Published",
            text_body=f"Daily ViralOS Summary: {stats['today_done']} uploaded today, {stats['success_rate']}% success rate.",
            html_body=_render_email(
                badge="Daily Digest",
                title="Your Daily Publishing Summary",
                subtitle="Here is how your Shorts &amp; Reels autopilot performed today.",
                body_html=body,
                accent="#8b5cf6",
            ),
            recipients=[recipient] if recipient else None,
        )

    def send_approval_request(self, recipient: str, name: str, title: str, review_url: str):
        safe_name = html_lib.escape(name)
        safe_title = html_lib.escape(title)
        body = (
            "<div style='width:100%;padding:18px 0;border-top:1px solid #334155;border-bottom:1px solid #334155;margin:16px 0'>"
            "<div style='font-size:11px;text-transform:uppercase;letter-spacing:1.2px;color:#fbbf24;margin-bottom:6px'>Clip Ready For Your Approval</div>"
            f"<div style='font-size:18px;font-weight:800;color:#ffffff'>{safe_title}</div>"
            "</div>"
            "<p style='font-size:14px;color:#cbd5e1;margin:0'>Log in to ViralOS Studio, choose whether to post on <b>YouTube Shorts</b>, <b>Instagram Reels</b>, or both, and tap <b>Approve &amp; Post</b>.</p>"
        )
        return self.send(
            subject=f"[Approval Needed] {title}",
            text_body=f"Hi {name}, your clip '{title}' is ready! Log in to approve and choose platforms: {review_url}",
            html_body=_render_email(
                badge="Approval Needed",
                title="Clip Ready — Please Approve",
                subtitle=f"Hi <b style='color:#e2e8f0'>{safe_name}</b>, your clip is ready in the queue and waiting for your permission before posting.",
                body_html=body,
                accent="#f59e0b",
                cta_label="Review & Approve Clip →",
                cta_url=review_url,
            ),
            recipients=[recipient],
        )
