"""
Google Calendar link for the Tasks feature.

A user connects any Google account they choose (not necessarily their portal
e-mail). When they start a task, it is added to that calendar as an all-day
event spanning the task's dates; later reschedules / tentative changes update
the same event.

Plain OAuth 2.0 + REST calls with `requests` (no extra dependency).
"""
import logging
import secrets
from datetime import timedelta
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.urls import reverse
from django.utils import timezone

logger = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/{calendar}/events"
SCOPES = "openid email https://www.googleapis.com/auth/calendar.events"
SESSION_STATE_KEY = "google_oauth_state"
TIMEOUT = 10


class GoogleCalendarError(Exception):
    pass


def is_configured():
    return bool(settings.GOOGLE_OAUTH_CLIENT_ID and settings.GOOGLE_OAUTH_CLIENT_SECRET)


def redirect_uri():
    return settings.GOOGLE_OAUTH_REDIRECT_URI or f"{settings.SITE_URL}{reverse('google_callback')}"


def authorization_url(request, login_hint=""):
    """Google consent screen; the user picks (or types) the Google account to link."""
    state = secrets.token_urlsafe(24)
    request.session[SESSION_STATE_KEY] = state
    params = {
        "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",          # we need a refresh token
        "prompt": "select_account consent",  # always let them choose the account
        "include_granted_scopes": "true",
        "state": state,
    }
    if login_hint:
        params["login_hint"] = login_hint
    return f"{AUTH_URL}?{urlencode(params)}"


def check_state(request, state):
    expected = request.session.pop(SESSION_STATE_KEY, None)
    return bool(expected and state and secrets.compare_digest(expected, state))


def _token_request(data):
    try:
        r = requests.post(TOKEN_URL, data={
            "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
            "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
            **data,
        }, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise GoogleCalendarError(f"Could not reach Google: {exc}") from exc
    if r.status_code != 200:
        raise GoogleCalendarError(f"Google refused the token request ({r.status_code}).")
    return r.json()


def connect_user(user, code):
    """Exchange the auth code, read the chosen account's e-mail and store the link."""
    from .models import GoogleCalendarLink

    tokens = _token_request({"code": code, "grant_type": "authorization_code", "redirect_uri": redirect_uri()})
    access = tokens.get("access_token", "")
    try:
        info = requests.get(USERINFO_URL, headers={"Authorization": f"Bearer {access}"}, timeout=TIMEOUT)
        email = info.json().get("email", "") if info.status_code == 200 else ""
    except requests.RequestException:
        email = ""
    existing = GoogleCalendarLink.objects.filter(user=user).first()
    refresh = tokens.get("refresh_token") or (existing.refresh_token if existing else "")
    if not refresh:
        raise GoogleCalendarError("Google did not return offline access. Please try connecting again.")
    link, _ = GoogleCalendarLink.objects.update_or_create(user=user, defaults={
        "google_email": email or (existing.google_email if existing else ""),
        "refresh_token": refresh,
        "access_token": access,
        "token_expiry": timezone.now() + timedelta(seconds=int(tokens.get("expires_in", 3600)) - 60),
    })
    return link


def disconnect_user(user):
    from .models import GoogleCalendarLink

    link = GoogleCalendarLink.objects.filter(user=user).first()
    if not link:
        return False
    try:
        requests.post(REVOKE_URL, params={"token": link.refresh_token}, timeout=TIMEOUT)
    except requests.RequestException:
        pass  # the local link is removed either way
    link.delete()
    return True


def _access_token(link):
    if link.access_token and link.token_expiry and link.token_expiry > timezone.now():
        return link.access_token
    tokens = _token_request({"refresh_token": link.refresh_token, "grant_type": "refresh_token"})
    link.access_token = tokens["access_token"]
    link.token_expiry = timezone.now() + timedelta(seconds=int(tokens.get("expires_in", 3600)) - 60)
    link.save(update_fields=["access_token", "token_expiry"])
    return link.access_token


def _event_body(task):
    from .task_utils import absolute_url, task_path

    start = task.actual_start_date or task.start_plan_date or timezone.localdate()
    end = task.end_plan_date or (task.deadline and timezone.localtime(task.deadline).date()) or start
    if end < start:
        end = start
    url = absolute_url(task_path(task))
    project = task.project.name if task.project else "General"
    lines = [task.body or "", "", f"Project: {project}", f"Priority: {(task.priority or '').upper()}",
             f"Created by: {task.created_by.full_name if task.created_by else '-'}"]
    if task.is_tentative:
        lines.append("⚠ Tentative dates — they may change.")
    lines.append(f"Task page: {url}")
    return {
        "summary": f"{'[Tentative] ' if task.is_tentative else ''}{task.display_title} · {project}",
        "description": "\n".join(lines),
        "start": {"date": start.isoformat()},
        "end": {"date": (end + timedelta(days=1)).isoformat()},  # all-day end is exclusive
        "status": "tentative" if task.is_tentative else "confirmed",
        "source": {"title": "Smart System Tasks", "url": url},
        "extendedProperties": {"private": {"ss_task_id": str(task.pk)}},
    }


def sync_task_event(task, create=False):
    """
    Create (create=True, used when the assignee starts the task) or update the
    task's event in the assignee's calendar. Returns (status, message) where
    status is "created", "updated", "skipped" or "failed". Never raises.
    """
    from .models import GoogleCalendarLink

    if not is_configured():
        return "skipped", "Google Calendar is not configured on the server."
    owner = task.employee
    link = GoogleCalendarLink.objects.filter(user=owner).first()
    if link is None:
        return "skipped", "The assignee has not connected Google Calendar."
    same_owner = task.google_event_id and task.google_event_user_id == owner.pk
    if not same_owner and not create:
        return "skipped", "No calendar event for this task yet."
    try:
        headers = {"Authorization": f"Bearer {_access_token(link)}"}
        base = EVENTS_URL.format(calendar=link.calendar_id)
        body = _event_body(task)
        if same_owner:
            r = requests.patch(f"{base}/{task.google_event_id}", json=body, headers=headers, timeout=TIMEOUT)
            if r.status_code == 200:
                return "updated", f"Updated in {link.google_email}'s Google Calendar."
            if r.status_code not in (404, 410) or not create:
                raise GoogleCalendarError(f"Google Calendar returned {r.status_code}.")
        r = requests.post(base, json=body, headers=headers, timeout=TIMEOUT)
        if r.status_code not in (200, 201):
            raise GoogleCalendarError(f"Google Calendar returned {r.status_code}.")
        task.google_event_id = r.json().get("id", "")
        task.google_event_user = owner
        task.save(update_fields=["google_event_id", "google_event_user"])
        return "created", f"Added to Google Calendar ({link.google_email})."
    except (GoogleCalendarError, requests.RequestException, KeyError, ValueError) as exc:
        logger.warning("Google Calendar sync failed for task %s: %s", task.pk, exc)
        return "failed", f"Could not update Google Calendar: {exc}"
