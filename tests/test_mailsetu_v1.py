"""Tests for MailSetu REST API v1 compliance (platform vs smtp mode) and magic login error handling."""
from __future__ import annotations

from unittest import mock

from ViralOS.server.services.mailsetu import MailSetuClient, _normalize_base_url


def test_normalize_base_url_strips_legacy_and_v1_suffixes():
    assert _normalize_base_url("https://example.run/v1/emails/send") == "https://example.run"
    assert _normalize_base_url("https://example.run/api/v1/send/") == "https://example.run"
    assert _normalize_base_url("https://example.run/v1") == "https://example.run"
    assert _normalize_base_url("") == "https://equivalent-alisa-spideyofficial777-c749c4c7.apps.mistral.run"


def test_platform_mode_configured_without_sender_and_omits_smtp_id():
    client = MailSetuClient(
        overrides={
            "mailsetu_base_url": "https://equivalent-alisa-spideyofficial777-c749c4c7.apps.mistral.run",
            "mailsetu_send_mode": "platform",
            "mailsetu_api_key": "ms_live_testkey",
            "mailsetu_smtp_id": "2",
            "mailsetu_from": "",
        }
    )
    assert client.send_mode == "platform"
    assert client.configured is True
    assert client.missing_config_reason() == ""

    fake_resp = mock.MagicMock()
    fake_resp.ok = True
    fake_resp.status_code = 200
    fake_resp.json.return_value = {"status": "accepted_by_smtp", "message_id": "<abc@mailsetu>"}

    with mock.patch("ViralOS.server.services.mailsetu.requests.post", return_value=fake_resp) as m_post:
        res = client.send("Test Subj", "Hello text", "<p>Hello</p>", recipients=["user@example.com"])

    assert res["status"] == "accepted_by_smtp"
    args, kwargs = m_post.call_args
    assert args[0] == "https://equivalent-alisa-spideyofficial777-c749c4c7.apps.mistral.run/v1/emails/send"
    assert kwargs["headers"]["Authorization"] == "Bearer ms_live_testkey"
    payload = kwargs["json"]
    assert payload["send_mode"] == "platform"
    assert "smtp_id" not in payload
    assert "from" not in payload
    assert payload["to"] == ["user@example.com"]


def test_smtp_mode_requires_sender_and_sends_smtp_id():
    unconf = MailSetuClient(
        overrides={
            "mailsetu_send_mode": "smtp",
            "mailsetu_api_key": "ms_live_testkey",
            "mailsetu_from": "",
        }
    )
    assert unconf.configured is False
    assert "MAILSETU_FROM" in unconf.missing_config_reason()

    client = MailSetuClient(
        overrides={
            "mailsetu_base_url": "https://equivalent-alisa-spideyofficial777-c749c4c7.apps.mistral.run/v1/emails/send",
            "mailsetu_send_mode": "smtp",
            "mailsetu_api_key": "ms_live_testkey",
            "mailsetu_smtp_id": "3",
            "mailsetu_from": "spideyfeedbackhub@gmail.com",
        }
    )
    assert client.configured is True

    fake_resp = mock.MagicMock()
    fake_resp.ok = True
    fake_resp.status_code = 200
    fake_resp.json.return_value = {"status": "accepted_by_smtp", "message_id": "<xyz@mailsetu>"}

    with mock.patch("ViralOS.server.services.mailsetu.requests.post", return_value=fake_resp) as m_post:
        res = client.send("Hello", "Body", "<p>Body</p>", recipients=["a@b.com"])

    assert res["status"] == "accepted_by_smtp"
    payload = m_post.call_args.kwargs["json"]
    assert payload["send_mode"] == "smtp"
    assert payload["smtp_id"] == 3
    assert payload["from"] == "spideyfeedbackhub@gmail.com"


def test_magic_login_start_returns_503_when_mailsetu_unconfigured():
    from ViralOS.server import app as app_mod

    unconfigured_client = MailSetuClient(overrides={"mailsetu_api_key": "", "mailsetu_from": ""})
    # Ensure cfg fallback doesn't accidentally populate an API key
    unconfigured_client.api_key = ""

    with mock.patch("ViralOS.server.routes.auth.get_global_mailsetu", return_value=unconfigured_client):
        c = app_mod.app.test_client()
        r = c.post("/api/auth/magic/start", json={"email": "vigneshmudhale777@gmail.com"})
        assert r.status_code == 503
        data = r.get_json()
        assert data["success"] is False
        assert "MAILSETU_API_KEY" in data["error"]


def test_magic_login_start_returns_200_when_mailsetu_accepts():
    from ViralOS.server import app as app_mod

    fake_client = mock.MagicMock()
    fake_client.configured = True
    fake_client.send_magic_login_link.return_value = {
        "status": "accepted_by_smtp",
        "message_id": "<ok@mailsetu>",
    }

    with mock.patch("ViralOS.server.routes.auth.get_global_mailsetu", return_value=fake_client):
        c = app_mod.app.test_client()
        r = c.post("/api/auth/magic/start", json={"email": "vigneshmudhale777@gmail.com"})
        assert r.status_code == 200
        data = r.get_json()
        assert data["success"] is True
        assert fake_client.send_magic_login_link.called
