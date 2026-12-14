"""Admin page: the Gmail account (and App Password) the portal sends e-mail from."""
import smtplib
import socket

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.shortcuts import redirect, render
from django.utils import timezone

from .mail_settings import clean_app_password, decrypt_password, encrypt_password, send_test_email
from .models import EmailSettings


def can_manage_email(user):
    return user.is_authenticated and (user.is_superuser or user.role == "admin")


def _explain(exc):
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return ("Gmail refused the sign-in. Check the address and that you used a 16-character "
                "App Password (not your normal Gmail password), with 2-Step Verification turned on.")
    if isinstance(exc, (socket.timeout, TimeoutError, ConnectionError, OSError)) and not isinstance(exc, smtplib.SMTPException):
        return f"Could not reach the mail server ({exc}). Check host/port and the server's internet access."
    return str(exc) or exc.__class__.__name__


@login_required
def email_settings(request):
    if not can_manage_email(request.user):
        raise PermissionDenied
    cfg = EmailSettings.objects.first() or EmailSettings(email="")
    if request.method == "POST":
        action = request.POST.get("action", "save")
        if action == "disable" and cfg.pk:
            cfg.is_active = False
            cfg.updated_by = request.user
            cfg.save()
            messages.info(request, "Portal e-mails now use the default account from the server configuration.")
            return redirect("email_settings")

        errors = []
        email = (request.POST.get("email") or "").strip().lower()
        try:
            validate_email(email)
        except ValidationError:
            errors.append("Enter a valid Gmail address.")
        new_password = clean_app_password(request.POST.get("app_password"))
        if new_password and len(new_password) < 8:
            errors.append("That doesn't look like an App Password (Google gives 16 letters).")
        if not new_password and (not cfg.password_encrypted or email != cfg.email):
            errors.append("Enter the App Password for this account.")
        try:
            port = int(request.POST.get("port") or 587)
        except ValueError:
            port, _ = 587, errors.append("Port must be a number.")
        if errors:
            for e in errors:
                messages.error(request, e)
            return render(request, "email_settings.html", _ctx(request, cfg, form=request.POST))

        cfg.email = email
        cfg.sender_name = (request.POST.get("sender_name") or "").strip()[:120] or "SmartSystem Portal"
        cfg.host = (request.POST.get("host") or "smtp.gmail.com").strip()
        cfg.port = port
        cfg.use_tls = request.POST.get("use_tls") == "on"
        cfg.is_active = True
        if new_password:
            cfg.password_encrypted = encrypt_password(new_password)
        cfg.updated_by = request.user
        password = new_password or decrypt_password(cfg.password_encrypted)

        if action == "test":
            to = (request.POST.get("test_to") or request.user.email or "").strip()
            try:
                send_test_email(cfg, password, to)
            except Exception as exc:  # report any SMTP/network problem to the admin
                # A failed test changes nothing: the account in use (if any) keeps working.
                error = _explain(exc)
                if cfg.pk:
                    EmailSettings.objects.filter(pk=cfg.pk).update(
                        last_test_at=timezone.now(), last_test_ok=False, last_test_error=error)
                messages.error(request, f"Test failed, nothing was changed. {error}")
                return render(request, "email_settings.html",
                              _ctx(request, EmailSettings.objects.first() or EmailSettings(email=""), form=request.POST))
            cfg.last_test_at, cfg.last_test_ok, cfg.last_test_error = timezone.now(), True, ""
            cfg.save()
            messages.success(request, f"Test e-mail sent to {to}. Portal e-mails are now sent from {cfg.email}.")
        else:
            cfg.last_test_ok = None
            cfg.save()
            messages.success(request, f"Saved. Portal e-mails are now sent from {cfg.email}. "
                                      f"Use “Save & send test” to make sure Gmail accepts it.")
        return redirect("email_settings")
    return render(request, "email_settings.html", _ctx(request, cfg))


def _ctx(request, cfg, form=None):
    using_db = bool(cfg.pk and cfg.is_active and cfg.password_encrypted and decrypt_password(cfg.password_encrypted))
    return {
        "cfg": cfg,
        "form": form or {},
        "has_password": bool(cfg.password_encrypted and decrypt_password(cfg.password_encrypted)),
        "using_db": using_db,
        "fallback_sender": getattr(settings, "EMAIL_HOST_USER", ""),
    }
