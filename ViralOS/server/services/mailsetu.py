"""MailSetu REST API v1 client: full-page non-card HTML email templates + per-admin live config."""
import html as html_lib
import logging
from typing import Dict, List, Optional, Tuple

import requests
from config import cfg

log = logging.getLogger("viralos.mailsetu")


def _normalize_base_url(raw: str) -> str:
    url = (raw or "").strip().rstrip("/")
    for suffix in ("/v1/emails/send", "/v1/emails/batch", "/v1/emails", "/api/v1/send", "/api/v1", "/v1"):
        if url.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
            break
    return url or "https://equivalent-alisa-spideyofficial777-c749c4c7.apps.mistral.run"


def _safe_http_url(raw: str) -> str:
    url = (raw or "").strip()
    if url.startswith(("https://", "http://")):
        return url
    return ""


def _render_email(
    badge: str,
    title: str,
    subtitle: str,
    body_html: str,
    accent: str = "#3b82f6",
    cta_label: str = "",
    cta_url: str = "",
    brand_name: str = "ViralOS Studio",
    footer_note: str = "",
) -> str:
    """Full-page, edge-to-edge, zero-card HTML email layout optimized for Gmail mobile & desktop."""
    safe_brand = html_lib.escape(brand_name or "ViralOS Studio")
    safe_badge = html_lib.escape(badge or "Update")
    safe_title = html_lib.escape(title or "")
    safe_cta_url = html_lib.escape(_safe_http_url(cta_url), quote=True)
    initials = "".join(ch for ch in (brand_name or "VO").upper() if ch.isalnum())[:2] or "VO"

    cta_block = ""
    if cta_label and safe_cta_url:
        cta_block = (
            "<tr><td style='padding:8px 32px 28px 32px'>"
            f"<a href='{safe_cta_url}' target='_blank' rel='noopener' "
            f"style='display:inline-block;background:{accent};color:#ffffff;"
            "text-decoration:none;font-weight:700;font-size:15px;letter-spacing:0.2px;"
            "padding:14px 30px;border-radius:6px'>"
            f"{html_lib.escape(cta_label)}</a>"
            "</td></tr>"
        )

    footer_extra = (
        f"<div style='margin-top:6px;color:#64748b'>{html_lib.escape(footer_note)}</div>"
        if footer_note
        else ""
    )

    return (
        "<!doctype html>"
        "<html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta name='color-scheme' content='dark light'>"
        "</head>"
        "<body style='margin:0;padding:0;width:100%;background:#0d1117;color:#e6edf3;"
        "font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif;"
        "-webkit-font-smoothing:antialiased'>"
        # Full-page edge-to-edge wrapper (strictly NO floating card/box)
        f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' "
        f"style='width:100%;min-width:100%;border-collapse:collapse;background:#0d1117;border-top:4px solid {accent}'>"
        # Top Full-Width Header Bar
        "<tr><td style='padding:22px 32px;border-bottom:1px solid #1f2937;background:#111622'>"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='width:100%;border-collapse:collapse'>"
        "<tr>"
        "<td align='left' valign='middle'>"
        f"<span style='display:inline-block;background:{accent};color:#ffffff;font-weight:800;"
        f"font-size:12px;letter-spacing:0.6px;padding:6px 9px;border-radius:6px;margin-right:10px;vertical-align:middle'>{initials}</span>"
        f"<span style='font-size:17px;font-weight:800;color:#ffffff;letter-spacing:-0.2px;vertical-align:middle'>{safe_brand}</span>"
        "</td>"
        "<td align='right' valign='middle'>"
        f"<span style='font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:1.4px;color:{accent}'>{safe_badge}</span>"
        "</td>"
        "</tr></table>"
        "</td></tr>"
        # Full-Width Hero Title & Subtitle Band
        "<tr><td style='padding:36px 32px 18px 32px'>"
        f"<h1 style='margin:0 0 12px 0;font-size:28px;line-height:1.22;font-weight:800;letter-spacing:-0.4px;color:#ffffff'>{safe_title}</h1>"
        f"<p style='margin:0;font-size:15px;line-height:1.65;color:#94a3b8'>{subtitle}</p>"
        "</td></tr>"
        # Full-Width Content Body
        f"<tr><td style='padding:10px 32px 24px 32px;font-size:15px;line-height:1.7;color:#cbd5e1'>{body_html}</td></tr>"
        # Optional Primary CTA Row
        f"{cta_block}"
        # Full-Width Footer Strip
        "<tr><td style='padding:22px 32px;border-top:1px solid #1f2937;background:#0a0e14;font-size:12px;color:#64748b;line-height:1.6'>"
        f"Sent by <strong style='color:#94a3b8'>{safe_brand}</strong> via ViralOS Studio."
        f"{footer_extra}"
        "<div style='margin-top:4px'>If you did not expect this email, you can safely ignore it.</div>"
        "</td></tr>"
        "</table></body></html>"
    )


def _paragraphs_html(raw_text: str) -> str:
    blocks = [b.strip() for b in (raw_text or "").replace("\r\n", "\n").split("\n\n") if b.strip()]
    if not blocks:
        return ""
    parts = []
    for block in blocks:
        safe = html_lib.escape(block).replace("\n", "<br>")
        parts.append(f"<p style='margin:0 0 14px 0;font-size:15px;line-height:1.7;color:#cbd5e1'>{safe}</p>")
    return "".join(parts)


def render_welcome_email(
    recipient_name: str = "there",
    brand_name: str = "ViralOS Studio",
    subject: str = "",
    message: str = "",
    material_url: str = "",
    material_label: str = "",
    cta_label: str = "Collect Material",
) -> Tuple[str, str, str]:
    """Template 1: Full-page non-card Welcome Email with optional material collection link."""
    clean_name = (recipient_name or "").strip() or "there"
    safe_name = html_lib.escape(clean_name)
    safe_brand = html_lib.escape(brand_name or "ViralOS Studio")
    clean_url = _safe_http_url(material_url)
    clean_cta = (cta_label or "").strip() or "Collect Material"
    clean_mat_label = (material_label or "").strip() or "Your Exclusive Resource"

    final_subject = (subject or "").strip() or f"Welcome to {brand_name or 'ViralOS Studio'}!"
    default_msg = (
        f"Hi {clean_name},\n\n"
        f"Thanks for joining {brand_name or 'ViralOS Studio'}. You're all set — we'll share our best updates, "
        "resources, and direct links right here in your inbox."
    )
    msg_text = (message or "").strip() or default_msg

    body_parts = [_paragraphs_html(msg_text)]
    if clean_url:
        safe_url = html_lib.escape(clean_url, quote=True)
        body_parts.append(
            "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' "
            "style='width:100%;border-collapse:collapse;margin:20px 0 6px 0;"
            "border-top:1px solid #1f2937;border-bottom:1px solid #1f2937'>"
            "<tr><td style='padding:16px 0'>"
            "<div style='font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:1.3px;color:#38bdf8;margin-bottom:6px'>"
            "Ready to Collect"
            "</div>"
            f"<div style='font-size:16px;font-weight:700;color:#ffffff;margin-bottom:6px'>{html_lib.escape(clean_mat_label)}</div>"
            f"<div style='font-size:13px;color:#94a3b8;word-break:break-all'>"
            f"Direct link: <a href='{safe_url}' target='_blank' rel='noopener' style='color:#60a5fa;text-decoration:underline'>{safe_url}</a>"
            "</div>"
            "</td></tr></table>"
        )

    html_body = _render_email(
        badge="Welcome",
        title=f"Welcome, {clean_name}!" if clean_name.lower() != "there" else f"Welcome to {brand_name or 'ViralOS Studio'}!",
        subtitle=f"Glad to have you with <strong style='color:#e2e8f0'>{safe_brand}</strong>.",
        body_html="".join(body_parts),
        accent="#3b82f6",
        cta_label=f"{clean_cta} →" if clean_url else "",
        cta_url=clean_url,
        brand_name=brand_name or "ViralOS Studio",
    )

    text_lines = [msg_text]
    if clean_url:
        text_lines.append("")
        text_lines.append(f"{clean_mat_label}: {clean_url}")
    text_body = "\n".join(text_lines)
    return final_subject, text_body, html_body


def render_link_delivery_email(
    recipient_name: str = "there",
    brand_name: str = "ViralOS Studio",
    subject: str = "",
    message: str = "",
    material_url: str = "",
    material_label: str = "",
    cta_label: str = "Collect Material",
) -> Tuple[str, str, str]:
    """Template 2: Full-page non-card Link & Material Delivery Mail for 1-click collection."""
    clean_name = (recipient_name or "").strip() or "there"
    safe_name = html_lib.escape(clean_name)
    clean_url = _safe_http_url(material_url)
    clean_cta = (cta_label or "").strip() or "Collect Material"
    clean_mat_label = (material_label or "").strip() or "Requested Material & Link"

    final_subject = (subject or "").strip() or f"Your material is ready — {clean_mat_label}"
    default_msg = (
        f"Hi {clean_name},\n\n"
        "Here is the direct link you requested. Tap the button below to open and collect your material right away."
    )
    msg_text = (message or "").strip() or default_msg

    body_parts = [_paragraphs_html(msg_text)]
    if clean_url:
        safe_url = html_lib.escape(clean_url, quote=True)
        body_parts.append(
            "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' "
            "style='width:100%;border-collapse:collapse;margin:20px 0 8px 0;"
            "border-top:1px solid #1f2937;border-bottom:1px solid #1f2937'>"
            "<tr>"
            "<td style='padding:14px 12px 14px 0;color:#94a3b8;font-size:13px;width:130px;border-bottom:1px solid #182230'>Material</td>"
            f"<td style='padding:14px 0;color:#ffffff;font-size:14px;font-weight:700;border-bottom:1px solid #182230'>{html_lib.escape(clean_mat_label)}</td>"
            "</tr>"
            "<tr>"
            "<td style='padding:14px 12px 14px 0;color:#94a3b8;font-size:13px'>Access Link</td>"
            f"<td style='padding:14px 0;font-size:13px;word-break:break-all'>"
            f"<a href='{safe_url}' target='_blank' rel='noopener' style='color:#34d399;text-decoration:underline;font-weight:600'>{safe_url}</a>"
            "</td>"
            "</tr>"
            "</table>"
            "<p style='margin:14px 0 0 0;font-size:13px;color:#94a3b8'>"
            "Button not working? Copy and paste the access link above directly into your browser."
            "</p>"
        )

    html_body = _render_email(
        badge="Material Delivery",
        title="Your Material Is Ready",
        subtitle=f"Hi <strong style='color:#e2e8f0'>{safe_name}</strong>, use the link below to collect your resource instantly.",
        body_html="".join(body_parts),
        accent="#10b981",
        cta_label=f"{clean_cta} →" if clean_url else "",
        cta_url=clean_url,
        brand_name=brand_name or "ViralOS Studio",
    )

    text_lines = [msg_text]
    if clean_url:
        text_lines.append("")
        text_lines.append(f"{clean_mat_label}")
        text_lines.append(f"Collect here: {clean_url}")
    text_body = "\n".join(text_lines)
    return final_subject, text_body, html_body


def render_template_email(
    template_type: str,
    recipient_name: str = "there",
    brand_name: str = "ViralOS Studio",
    subject: str = "",
    message: str = "",
    material_url: str = "",
    material_label: str = "",
    cta_label: str = "Collect Material",
) -> Tuple[str, str, str]:
    """Dispatch between the 2 full-page templates: 'welcome' and 'link_mail'."""
    t = (template_type or "welcome").strip().lower()
    if t in ("link_mail", "link", "material", "resource"):
        return render_link_delivery_email(
            recipient_name=recipient_name,
            brand_name=brand_name,
            subject=subject,
            message=message,
            material_url=material_url,
            material_label=material_label,
            cta_label=cta_label,
        )
    return render_welcome_email(
        recipient_name=recipient_name,
        brand_name=brand_name,
        subject=subject,
        message=message,
        material_url=material_url,
        material_label=material_label,
        cta_label=cta_label,
    )


class MailSetuClient:
    def __init__(self, overrides: Optional[Dict[str, str]] = None):
        ov = overrides or {}
        base_raw = ov.get("mailsetu_base_url") or cfg.MAILSETU_BASE_URL
        self.base_url = _normalize_base_url(base_raw)
        self.api_key = (ov.get("mailsetu_api_key") or cfg.MAILSETU_API_KEY or "").strip()
        raw_smtp = (ov.get("mailsetu_smtp_id") or cfg.MAILSETU_SMTP_ID or "1").strip()
        try:
            self.smtp_id = int(raw_smtp)
        except ValueError:
            self.smtp_id = 0 if raw_smtp.lower() == "platform" else 1
        self.sender = (ov.get("mailsetu_from") or cfg.MAILSETU_FROM or "").strip()
        self.reply_to = (ov.get("mailsetu_reply_to") or cfg.MAILSETU_REPLY_TO or "").strip()
        self.default_to = (ov.get("notify_email_to") or cfg.NOTIFY_EMAIL_TO or "").strip()

        raw_mode = (ov.get("mailsetu_send_mode") or cfg.MAILSETU_SEND_MODE or "").strip().lower()
        if raw_mode in ("platform", "smtp"):
            self.send_mode = raw_mode
        elif raw_smtp.lower() in ("platform", "0", "") or not self.sender:
            self.send_mode = "platform"
        else:
            self.send_mode = "smtp"

    @property
    def configured(self) -> bool:
        if self.send_mode == "platform":
            return bool(self.api_key)
        return bool(self.api_key and self.sender)

    def missing_config_reason(self) -> str:
        missing = []
        if not self.api_key:
            missing.append("MAILSETU_API_KEY")
        if self.send_mode == "smtp" and not self.sender:
            missing.append("MAILSETU_FROM (required in smtp mode; or set MAILSETU_SEND_MODE=platform)")
        return f"Missing {', '.join(missing)}" if missing else ""

    def send(
        self,
        subject: str,
        text_body: str,
        html_body: str,
        recipients: Optional[List[str]] = None,
        reply_to: Optional[str] = None,
        cc: Optional[List[str]] = None,
        bcc: Optional[List[str]] = None,
        attachments: Optional[List[Dict]] = None,
        webhook_url: Optional[str] = None,
    ) -> Optional[Dict]:
        if isinstance(recipients, str):
            to_list = [e.strip() for e in recipients.split(",") if e.strip()]
        else:
            to_list = [e.strip() for e in (recipients or []) if e and e.strip()]
        if not to_list:
            to_list = [e.strip() for e in self.default_to.split(",") if e.strip()]

        if not self.configured or not to_list:
            reason = self.missing_config_reason() or "no recipient address"
            log.warning(
                "[MailSetu offline/unconfigured] %s (mode=%s) — would send '%s' to %s",
                reason,
                self.send_mode,
                subject,
                to_list,
            )
            return None

        payload: Dict = {
            "send_mode": self.send_mode,
            "to": to_list,
            "subject": subject[:998],
            "text": text_body,
            "html": html_body,
        }
        if self.send_mode == "smtp":
            payload["smtp_id"] = self.smtp_id
            payload["from"] = self.sender
        elif self.sender:
            # Per MailSetu v1 docs: omit smtp_id in platform mode; `from` is optional.
            payload["from"] = self.sender

        eff_reply_to = (reply_to or self.reply_to or "").strip()
        if eff_reply_to:
            payload["reply_to"] = eff_reply_to
        if cc:
            payload["cc"] = cc
        if bcc:
            payload["bcc"] = bcc
        if attachments:
            payload["attachments"] = attachments
        if webhook_url:
            payload["webhook_url"] = webhook_url

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        endpoint = f"{self.base_url}/v1/emails/send"
        try:
            r = requests.post(endpoint, json=payload, headers=headers, timeout=30)
            body: Dict = {}
            try:
                parsed = r.json()
                if isinstance(parsed, dict):
                    body = parsed
            except Exception:
                pass
            if not r.ok or body.get("status") == "failed":
                detail = (
                    body.get("detail")
                    or body.get("error")
                    or body.get("message")
                    or (r.text or "").strip()[:240]
                    or r.reason
                )
                if self.send_mode == "smtp":
                    hint = f" (mode=smtp, SMTP ID={self.smtp_id}, From={self.sender})"
                else:
                    hint = " (mode=platform; check MAILSETU_API_KEY & verified sender)"
                msg = f"MailSetu HTTP {r.status_code}: {detail}{hint}"
                log.warning("%s [url=%s]", msg, endpoint)
                return {"error": msg, "status_code": r.status_code}
            log.info(
                "[MailSetu sent] mode=%s to=%s subject='%s' status=%s message_id=%s",
                self.send_mode,
                to_list,
                subject[:80],
                body.get("status", "ok"),
                body.get("message_id", ""),
            )
            return body
        except Exception as exc:
            log.warning("MailSetu connection error: %s [url=%s]", exc, endpoint)
            return {"error": f"MailSetu connection error: {exc}"}

    def send_template_email(
        self,
        template_type: str,
        recipients: List[str],
        recipient_name: str = "there",
        brand_name: str = "ViralOS Studio",
        subject: str = "",
        message: str = "",
        material_url: str = "",
        material_label: str = "",
        cta_label: str = "Collect Material",
    ) -> Optional[Dict]:
        """Render and send either 'welcome' or 'link_mail' full-page template."""
        final_subject, text_body, html_body = render_template_email(
            template_type=template_type,
            recipient_name=recipient_name,
            brand_name=brand_name,
            subject=subject,
            message=message,
            material_url=material_url,
            material_label=material_label,
            cta_label=cta_label,
        )
        return self.send(
            subject=final_subject,
            text_body=text_body,
            html_body=html_body,
            recipients=recipients,
        )

    def send_email_verification(self, email: str, name: str, code: str):
        safe_name = html_lib.escape(name)
        body = (
            "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' "
            "style='width:100%;border-collapse:collapse;border-top:1px solid #1f2937;border-bottom:1px solid #1f2937;margin:12px 0 18px 0'>"
            "<tr><td style='padding:22px 0'>"
            "<div style='font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:1.5px;color:#94a3b8;margin-bottom:8px'>Your 6-Digit Verification Code</div>"
            f"<div style='font-family:SFMono-Regular,Consolas,Menlo,monospace;font-size:40px;font-weight:800;letter-spacing:10px;color:#34d399'>{html_lib.escape(code)}</div>"
            "</td></tr></table>"
            "<p style='font-size:14px;color:#cbd5e1;margin:0'>This code expires in <b>15 minutes</b>. Enter it on the ViralOS Studio verification page to unlock your creator workspace.</p>"
        )
        return self.send(
            subject=f"{code} is your ViralOS Studio verification code",
            text_body=f"Hi {name},\n\nYour ViralOS Studio email verification code is: {code}\nThis code expires in 15 minutes.",
            html_body=_render_email(
                badge="Welcome & Verify",
                title=f"Welcome to ViralOS, {name}",
                subtitle=f"Hi <strong style='color:#e2e8f0'>{safe_name}</strong>, use the 6-digit code below to verify your email address and activate your workspace.",
                body_html=body,
                accent="#10b981",
            ),
            recipients=[email],
        )

    def send_magic_login_link(self, recipient: str, name: str, magic_url: str, otp_code: str = ""):
        safe_name = html_lib.escape(name or "Creator")
        safe_url = html_lib.escape(magic_url)
        body = (
            f"<p style='font-size:15px;color:#cbd5e1;line-height:1.7;margin:0 0 14px 0'>Hi <strong style='color:#ffffff'>{safe_name}</strong>, click the button below to sign in to your ViralOS Studio account. If you open this link on a different device, we'll show you a 6-digit verification code to enter on your original browser.</p>"
            f"<p style='font-size:12px;color:#64748b;margin:16px 0 0 0;word-break:break-all'>This link expires in 10 minutes. Or copy and paste this URL:<br/>{safe_url}</p>"
        )
        return self.send(
            subject="Sign in to ViralOS Studio",
            text_body=f"Hi {name}, sign in to ViralOS Studio using this link (expires in 10 minutes):\n\n{magic_url}\n",
            html_body=_render_email(
                badge="One-Click Sign In",
                title="Sign in to ViralOS Studio",
                subtitle="Click the button below to sign in — no password needed.",
                body_html=body,
                accent="#3b82f6",
                cta_label="Sign in to ViralOS Studio →",
                cta_url=magic_url,
            ),
            recipients=[recipient],
        )

    def send_admin_otp(self, admin_email: str, admin_name: str, code: str):
        safe_name = html_lib.escape(admin_name)
        body = (
            "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' "
            "style='width:100%;border-collapse:collapse;border-top:1px solid #3f1d2e;border-bottom:1px solid #3f1d2e;margin:12px 0 18px 0'>"
            "<tr><td style='padding:22px 0'>"
            "<div style='font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:1.5px;color:#fda4af;margin-bottom:8px'>One-Time Admin Security Code</div>"
            f"<div style='font-family:SFMono-Regular,Consolas,Menlo,monospace;font-size:42px;font-weight:800;letter-spacing:10px;color:#fb7185'>{html_lib.escape(code)}</div>"
            "</td></tr></table>"
            "<p style='font-size:14px;color:#cbd5e1;margin:0'>Valid for <b>5 minutes</b> only. Sent exclusively to your protected Default Admin Email.</p>"
        )
        return self.send(
            subject=f"{code} — ViralOS Admin Panel Security OTP",
            text_body=f"Admin Login Alert for {admin_name}.\nYour 6-digit Admin Panel OTP is: {code}\nExpires in 5 minutes.",
            html_body=_render_email(
                badge="Admin 2FA Security",
                title="Admin Panel Verification",
                subtitle=f"Admin <strong style='color:#e2e8f0'>{safe_name}</strong> requested access to the ViralOS Platform Control Center.",
                body_html=body,
                accent="#f43f5e",
            ),
            recipients=[admin_email],
        )

    def notify_upload_success(self, job_id: str, title: str, yt_url: str, ig_id: str, recipient: Optional[str] = None):
        safe_title = html_lib.escape(title)
        yt_cell = f"<a href='{html_lib.escape(yt_url, quote=True)}' style='color:#60a5fa;font-weight:700'>{html_lib.escape(yt_url)}</a>" if yt_url else "<span style='color:#64748b'>Skipped</span>"
        ig_cell = html_lib.escape(ig_id) if ig_id else "<span style='color:#64748b;font-weight:400'>Skipped</span>"
        rows = (
            "<table width='100%' cellpadding='0' cellspacing='0' style='width:100%;border-collapse:collapse;font-size:14px;border-top:1px solid #1f2937'>"
            f"<tr><td style='padding:12px 0;border-bottom:1px solid #1f2937;color:#94a3b8;width:140px'>Clip Title</td>"
            f"<td style='padding:12px 0;border-bottom:1px solid #1f2937;color:#ffffff;font-weight:700'>{safe_title}</td></tr>"
            f"<tr><td style='padding:12px 0;border-bottom:1px solid #1f2937;color:#94a3b8'>YouTube Shorts</td>"
            f"<td style='padding:12px 0;border-bottom:1px solid #1f2937'>{yt_cell}</td></tr>"
            f"<tr><td style='padding:12px 0;border-bottom:1px solid #1f2937;color:#94a3b8'>Instagram Reel</td>"
            f"<td style='padding:12px 0;border-bottom:1px solid #1f2937;color:#e879f9;font-weight:700'>{ig_cell}</td></tr>"
            f"<tr><td style='padding:12px 0;color:#94a3b8'>Job ID</td>"
            f"<td style='padding:12px 0;font-family:monospace;color:#cbd5e1'>{html_lib.escape(job_id)}</td></tr>"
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
            "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' "
            "style='width:100%;border-collapse:collapse;border-top:1px solid #3f1d2e;border-bottom:1px solid #3f1d2e;font-size:14px'>"
            f"<tr><td style='padding:16px 0'>"
            f"<p style='margin:0 0 8px 0'><b style='color:#94a3b8'>Clip:</b> <span style='color:#ffffff'>{html_lib.escape(title)}</span></p>"
            f"<p style='margin:0 0 8px 0'><b style='color:#94a3b8'>Attempts:</b> {retry_count} / {max_retries}</p>"
            f"<p style='margin:0'><b style='color:#fda4af'>Error:</b> <code style='color:#fecdd3'>{html_lib.escape(error)}</code></p>"
            "</td></tr></table>"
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

    def send_daily_digest(self, stats: Dict, recent_jobs: List[Dict], recipient: Optional[str] = None, growth_summary: Optional[Dict] = None):
        row_parts = []
        for j in recent_jobs[:10]:
            yt_u = j.get("youtube_url") or ""
            link_cell = f"<a href='{html_lib.escape(yt_u, quote=True)}' style='color:#60a5fa'>Watch ↗</a>" if yt_u else "-"
            row_parts.append(
                f"<tr><td style='padding:10px 8px 10px 0;border-bottom:1px solid #1f2937;color:#f1f5f9;font-weight:600'>{html_lib.escape(j['title'])}</td>"
                f"<td style='padding:10px 8px;border-bottom:1px solid #1f2937;color:#34d399;text-transform:uppercase;font-size:11px;font-weight:700'>{html_lib.escape(j['status'])}</td>"
                f"<td style='padding:10px 0 10px 8px;border-bottom:1px solid #1f2937'>{link_cell}</td></tr>"
            )
        rows_html = "".join(row_parts) or "<tr><td colspan='3' style='padding:16px 0;color:#64748b'>No clips recorded yet today.</td></tr>"
        body = (
            "<table width='100%' cellpadding='0' cellspacing='0' style='width:100%;border-collapse:collapse;margin-bottom:22px;border-top:1px solid #1f2937;border-bottom:1px solid #1f2937'>"
            "<tr>"
            f"<td style='padding:16px 8px 16px 0'><div style='font-size:11px;color:#94a3b8;text-transform:uppercase'>Today</div><div style='font-size:24px;font-weight:800;color:#60a5fa'>{stats['today_done']} / {stats['daily_goal']}</div></td>"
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
                accent="#3b82f6",
            ),
            recipients=[recipient] if recipient else None,
        )

    def send_approval_request(self, recipient: str, name: str, title: str, review_url: str):
        safe_name = html_lib.escape(name)
        safe_title = html_lib.escape(title)
        body = (
            "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' "
            "style='width:100%;border-collapse:collapse;border-top:1px solid #334155;border-bottom:1px solid #334155;margin:12px 0 18px 0'>"
            "<tr><td style='padding:18px 0'>"
            "<div style='font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:1.2px;color:#fbbf24;margin-bottom:6px'>Clip Ready For Your Approval</div>"
            f"<div style='font-size:18px;font-weight:800;color:#ffffff'>{safe_title}</div>"
            "</td></tr></table>"
            "<p style='font-size:14px;color:#cbd5e1;margin:0'>Log in to ViralOS Studio, choose whether to post on <b>YouTube Shorts</b>, <b>Instagram Reels</b>, or both, and tap <b>Approve &amp; Post</b>.</p>"
        )
        return self.send(
            subject=f"[Approval Needed] {title}",
            text_body=f"Hi {name}, your clip '{title}' is ready! Log in to approve and choose platforms: {review_url}",
            html_body=_render_email(
                badge="Approval Needed",
                title="Clip Ready — Please Approve",
                subtitle=f"Hi <strong style='color:#e2e8f0'>{safe_name}</strong>, your clip is ready in the queue and waiting for your permission before posting.",
                body_html=body,
                accent="#f59e0b",
                cta_label="Review & Approve Clip →",
                cta_url=review_url,
            ),
            recipients=[recipient],
        )

    def send_health_alert(self, alerts: List[str], disk_info: Optional[Dict] = None, recipient: Optional[str] = None):
        """Send a proactive server health alert (low disk space, expiring IG token, stale cookies)."""
        if not alerts:
            return {"ok": False, "reason": "no_alerts"}
        disk_info = disk_info or {}
        bullet_txt = "\n".join(f"- {a}" for a in alerts)
        text_body = (
            "ViralOS Proactive Health Alert\n\n"
            f"Issues detected:\n{bullet_txt}\n\n"
            f"Storage: {disk_info.get('used_mb', 0)} MB / {disk_info.get('total_mb', 0)} MB "
            f"({disk_info.get('used_pct', 0)}% used)\n"
        )
        items_html = "".join(f"<li style='margin:6px 0'>{html_lib.escape(str(a))}</li>" for a in alerts)
        storage_line = ""
        if disk_info:
            storage_line = (
                f"<p style='margin-top:14px'><b>Server Storage:</b> "
                f"{disk_info.get('used_mb', 0)} MB / {disk_info.get('total_mb', 0)} MB ({disk_info.get('used_pct', 0)}%)</p>"
            )
        body_html = f"<ul style='padding-left:18px;margin:0'>{items_html}</ul>{storage_line}"
        base_url = getattr(self, "public_base_url", "") or ""
        html_body = _render_email(
            badge="Health Alert",
            title="Action Needed on Your ViralOS Server",
            subtitle="ViralOS detected one or more health warnings that could interrupt upcoming auto-posts.",
            body_html=body_html,
            accent="#f59e0b",
            cta_label="Open Growth & Health",
            cta_url=f"{_normalize_base_url(base_url)}/growth" if base_url else "",
            footer_note="Alerts are throttled to at most once every 24 hours per check.",
        )
        return self.send("[Alert] ViralOS Health Warning", text_body, html_body, recipient=recipient)
