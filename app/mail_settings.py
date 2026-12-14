"""
Sending account for portal e-mails, editable from the Email Settings page.

Every e-mail in the portal goes through Django's mail layer, so a custom
backend (DatabaseSMTPBackend) is enough: it reads the saved Gmail account and
App Password and also sets the From header to that account (Gmail rejects or
rewrites a From address that isn't the signed-in account).
"""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.mail import get_connection
from django.core.mail.backends.smtp import EmailBackend as SMTPBackend
from django.core.mail.message import EmailMultiAlternatives


def _fernet():
    key = hashlib.sha256(("email-settings:" + settings.SECRET_KEY).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt_password(raw):
    return _fernet().encrypt(raw.encode()).decode() if raw else ""


def decrypt_password(token):
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:  # SECRET_KEY changed: the password has to be entered again
        return ""


def clean_app_password(raw):
    """Google shows App Passwords as 'abcd efgh ijkl mnop' — spaces are not part of it."""
    return "".join((raw or "").split())


def active_settings():
    from .models import EmailSettings
    try:
        cfg = EmailSettings.objects.filter(is_active=True).first()
    except Exception:  # table missing (before migrate) or DB not ready
        return None
    if cfg and cfg.email and cfg.password_encrypted and decrypt_password(cfg.password_encrypted):
        return cfg
    return None


def from_header(cfg):
    return f"{cfg.sender_name} <{cfg.email}>" if cfg.sender_name else cfg.email


class DatabaseSMTPBackend(SMTPBackend):
    """SMTP backend that uses the account saved on the Email Settings page (falls back to settings.py)."""

    def __init__(self, *args, **kwargs):
        self.portal_cfg = active_settings()
        if self.portal_cfg:
            c = self.portal_cfg
            kwargs.update(host=c.host, port=c.port, username=c.email,
                          password=decrypt_password(c.password_encrypted),
                          use_tls=c.use_tls, use_ssl=(not c.use_tls and c.port == 465))
        kwargs.setdefault("timeout", 20)
        super().__init__(*args, **kwargs)

    def send_messages(self, email_messages):
        if self.portal_cfg:
            sender = from_header(self.portal_cfg)
            for m in email_messages:
                m.from_email = sender
        return super().send_messages(email_messages)


def send_test_email(cfg, password, to):
    """Send one message with the given settings (not necessarily saved yet). Raises on failure."""
    conn = get_connection("django.core.mail.backends.smtp.EmailBackend", host=cfg.host, port=cfg.port,
                          username=cfg.email, password=password, use_tls=cfg.use_tls,
                          use_ssl=(not cfg.use_tls and cfg.port == 465), timeout=20, fail_silently=False)
    msg = EmailMultiAlternatives(
        "✅ Smart System portal — test e-mail",
        f"This is a test from the Email Settings page.\nPortal e-mails are now sent from {cfg.email}.",
        from_header(cfg), [to], connection=conn)
    msg.attach_alternative(
        f"<div style='font-family:Arial,sans-serif'><h2 style='color:#16a34a'>✅ It works</h2>"
        f"<p>This is a test from the <b>Email Settings</b> page.</p>"
        f"<p>Portal e-mails are now sent from <b>{cfg.email}</b>.</p></div>", "text/html")
    msg.send()
