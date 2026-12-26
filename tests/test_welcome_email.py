"""Tests for the welcome email sent when someone creates an account."""

from unittest.mock import patch

import pytest

from extensions import mail
from models import User


@pytest.fixture(autouse=True)
def suppress_mail(app, monkeypatch):
    """Record messages without ever opening a real SMTP connection."""
    state = app.extensions["mail"]
    monkeypatch.setattr(state, "suppress", True)
    monkeypatch.setattr(state, "default_sender", "test@example.com")


def _register(client, username="newcook", email="newcook@example.com"):
    return client.post(
        "/register",
        data={"username": username, "email": email, "password": "password123"},
    )


@pytest.mark.integration
class TestWelcomeEmail:
    def test_registration_sends_welcome_email(self, app, client):
        with mail.record_messages() as outbox:
            response = _register(client)

        assert response.status_code == 302
        assert len(outbox) == 1
        msg = outbox[0]
        assert msg.recipients == ["newcook@example.com"]
        assert "Welcome to Auto-Cart" in msg.subject
        assert "Hi Newcook!" in msg.html
        assert "Hi Newcook!" in msg.body

    def test_welcome_email_has_no_signup_pitch(self, app, client):
        with mail.record_messages() as outbox:
            _register(client, "pitchcheck", "pitchcheck@example.com")

        msg = outbox[0]
        for text in (msg.html, msg.body):
            lowered = text.lower()
            assert "/register" not in lowered
            assert "free account" not in lowered
            assert "try auto-cart" not in lowered
            assert "credit card" not in lowered

    def test_welcome_email_escapes_username(self, app, client):
        with mail.record_messages() as outbox:
            _register(client, "<b>x</b>", "escape@example.com")

        assert "<b>x</b>" not in outbox[0].html

    def test_mail_failure_does_not_block_signup(self, app, client):
        with patch("routes.auth.send_welcome_email", side_effect=RuntimeError("smtp down")):
            response = _register(client, "mailfail", "mailfail@example.com")

        assert response.status_code == 302
        with app.app_context():
            assert User.query.filter_by(email="mailfail@example.com").first()
