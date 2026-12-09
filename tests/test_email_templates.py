"""Unit tests for full-page non-card Welcome & Link Mail templates and campaign persistence."""

from __future__ import annotations

from pathlib import Path

from ViralOS.server.services.mailsetu import (
    render_link_delivery_email,
    render_template_email,
    render_welcome_email,
)
from ViralOS.server.instagram.store import InstagramStore


def test_welcome_email_is_full_page_non_card_and_supports_material_link():
    subj, text, html = render_welcome_email(
        recipient_name="Aarav",
        brand_name="ViralOS Studio",
        subject="Welcome aboard!",
        message="Thanks for joining our creator community.",
        material_url="https://drive.google.com/file/d/abc123/view",
        material_label="Starter LUT Pack",
        cta_label="Collect Material",
    )
    assert subj == "Welcome aboard!"
    assert "width:100%" in html
    assert "box-shadow" not in html
    assert "max-width:600px" not in html
    assert "Starter LUT Pack" in html
    assert "https://drive.google.com/file/d/abc123/view" in html
    assert "Collect Material →" in html
    assert "https://drive.google.com/file/d/abc123/view" in text


def test_link_delivery_email_renders_material_link_and_blocks_unsafe_scheme():
    subj, text, html = render_link_delivery_email(
        recipient_name="Riya",
        brand_name="@spideyxofficial777",
        subject="",
        message="Here is your PDF guide.",
        material_url="https://example.com/guide.pdf",
        material_label="BGMI Pro Guide PDF",
        cta_label="Download Guide",
    )
    assert "BGMI Pro Guide PDF" in subj
    assert "width:100%" in html
    assert "box-shadow" not in html
    assert "https://example.com/guide.pdf" in html
    assert "Download Guide →" in html
    assert "Collect here: https://example.com/guide.pdf" in text

    # Unsafe javascript: URL must be stripped
    _, _, bad_html = render_template_email(
        template_type="link_mail",
        recipient_name="Test",
        material_url="javascript:alert(1)",
    )
    assert "javascript:alert" not in bad_html


def test_campaign_persists_email_template_and_cta_label(tmp_path: Path):
    store = InstagramStore(tmp_path / "ig_email_test.db")
    acc = store.upsert_account(
        user_id=1,
        instagram_id="17841400001",
        username="spideyxofficial777",
        access_token="tok",
    )
    created = store.create_campaign(
        user_id=1,
        data={
            "account_id": acc["id"],
            "name": "Guide Funnel",
            "trigger_type": "comment",
            "keywords": ["guide"],
            "reward_dm_text": "Check your email!",
            "lead_capture_enabled": True,
            "lead_capture_type": "email",
            "lead_capture_send_welcome_email": True,
            "lead_capture_email_template": "link_mail",
            "lead_capture_email_subject": "Collect your Guide",
            "lead_capture_email_body": "Tap below to collect your guide.",
            "lead_capture_email_attachment_url": "https://example.com/material.pdf",
            "lead_capture_email_cta_label": "Collect PDF",
        },
    )
    cid = created["id"]
    camp = store.get_campaign(cid, user_id=1)
    assert camp["lead_capture_email_template"] == "link_mail"
    assert camp["lead_capture_email_attachment_url"] == "https://example.com/material.pdf"
    assert camp["lead_capture_email_cta_label"] == "Collect PDF"

    dup = store.duplicate_campaign(cid, user_id=1)
    assert dup["lead_capture_email_template"] == "link_mail"
    assert dup["lead_capture_email_cta_label"] == "Collect PDF"
