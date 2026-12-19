"""
Shared helpers for the Tasks feature: who can see whom, team grouping,
task permissions and notifications (in-app + e-mail).
"""
import re
from datetime import datetime, time, timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.db.models import Count, Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.safestring import mark_safe

from .models import Assignement, CustomUser, Notification, TaskActivity, Team

NO_TEAM_LABEL = "No Team"


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------
def has_full_access(user):
    """Admin, Maximo manager, top management, delivery/project managers, CEO."""
    return bool(user and user.is_authenticated and (
        user.is_superuser or user.role in CustomUser.FULL_ACCESS_ROLES
    ))


def is_leader(user):
    return bool(user and user.is_authenticated and user.role == "leader")


def can_manage_tasks(user):
    return has_full_access(user) or is_leader(user)


# ---------------------------------------------------------------------------
# Visibility
# ---------------------------------------------------------------------------
def leader_team_filter(user):
    """Q() matching the members of the team(s) this leader leads (plus their own team)."""
    q = Q(team__team_lead=user.full_name)
    if user.team_id:
        q |= Q(team_id=user.team_id)
    return q


def visible_employees(user, include_self=True):
    """
    People `user` may see/assign on the Tasks screens:
    - managers/admins/maximo manager: everybody
    - leaders: only their own team
    - others: nobody (only themselves if include_self)
    Hidden people (hide_from_tasks) are always excluded.
    """
    qs = CustomUser.objects.filter(is_active=True, hide_from_tasks=False)
    if has_full_access(user):
        pass
    elif is_leader(user):
        qs = qs.filter(leader_team_filter(user))
    else:
        qs = qs.filter(pk=user.pk) if include_self else qs.none()
    if not include_self:
        qs = qs.exclude(pk=user.pk)
    return qs.select_related("team")


def visible_teams(user):
    if has_full_access(user):
        return Team.objects.all().order_by("title")
    if is_leader(user):
        q = Q(team_lead=user.full_name)
        if user.team_id:
            q |= Q(pk=user.team_id)
        return Team.objects.filter(q).order_by("title")
    return Team.objects.none()


def team_leader_of(team):
    """The CustomUser who leads `team` (Team.team_lead stores the leader's full name)."""
    if not team or not team.team_lead:
        return None
    return (CustomUser.objects.filter(full_name=team.team_lead, is_active=True)
            .order_by("-role").first())


def open_task_counts(employee_qs):
    return {
        row["employee"]: row["n"]
        for row in Assignement.objects.filter(employee__in=employee_qs,
                                              status__in=Assignement.OPEN_STATUSES)
        .values("employee").annotate(n=Count("id"))
    }


def grouped_members(user):
    """
    Team members grouped by team (and a trailing "No Team" group), each group
    sorted by open-task count (busiest first). Returns a list of dicts:
    [{"key", "title", "members": [{"id","name","username","open_tasks"}], "open_total"}]
    """
    employees = list(visible_employees(user))
    counts = open_task_counts([e.pk for e in employees])
    groups = {}
    for e in employees:
        key = e.team_id or 0
        title = (e.team.title.replace("_", " ") if e.team else NO_TEAM_LABEL)
        g = groups.setdefault(key, {"key": f"team-{key}", "title": title, "members": [], "open_total": 0})
        n = counts.get(e.pk, 0)
        g["members"].append({
            "id": e.pk,
            "name": e.full_name or e.username,
            "username": e.username,
            "role": e.get_role_display().strip(),
            "open_tasks": n,
            "team_id": e.team_id,
            "team": title,
        })
        g["open_total"] += n
    for g in groups.values():
        g["members"].sort(key=lambda m: (-m["open_tasks"], m["name"].lower()))
    ordered = sorted((g for k, g in groups.items() if k), key=lambda g: g["title"].lower())
    if 0 in groups:
        ordered.append(groups[0])
    return ordered


# ---------------------------------------------------------------------------
# Task permissions
# ---------------------------------------------------------------------------
def leads_employee(user, employee):
    return is_leader(user) and CustomUser.objects.filter(
        Q(pk=employee.pk) & leader_team_filter(user)).exists()


def can_view_task(user, task):
    """
    Creator, current assignee, managers, the assignee's leader, and anyone who
    handled the task along the way (forwarded it / appears in its history).
    """
    return (user.pk in (task.employee_id, task.created_by_id, task.distributed_by_id)
            or has_full_access(user)
            or leads_employee(user, task.employee)
            or task.activities.filter(author=user).exists()
            or task.comments.filter(Q(author=user) | Q(mentions=user)).exists())


def can_supervise_task(user, task):
    """Creator, managers/admins, or the assignee's team leader."""
    return (user.pk == task.created_by_id
            or has_full_access(user)
            or (user.pk != task.employee_id and leads_employee(user, task.employee)))


def can_reschedule_task(user, task):
    """The assignee (own task) or anyone supervising it."""
    return user.pk == task.employee_id or can_supervise_task(user, task)


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
def notify(recipient, title, message="", url="", task=None, email_html=None, email_subject=None):
    """
    Create an in-app notification and (optionally) send an e-mail.
    Returns True if the e-mail was sent (or not requested), False if it failed.
    """
    if recipient is None:
        return False
    Notification.objects.create(recipient=recipient, title=title[:200], message=message,
                                url=url, task=task)
    if email_html is None and email_subject is None:
        return True
    if not recipient.email:
        return False
    try:
        send_mail(
            subject=email_subject or title,
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[recipient.email],
            html_message=email_html,
            fail_silently=False,
        )
        return True
    except Exception:
        return False


def log_activity(task, author, kind, message="", old_value="", new_value=""):
    return TaskActivity.objects.create(task=task, author=author, kind=kind, message=message,
                                       old_value=str(old_value or ""), new_value=str(new_value or ""))


# ---------------------------------------------------------------------------
# Links in e-mails
# ---------------------------------------------------------------------------
def absolute_url(path):
    """Public URL for e-mails (settings.SITE_URL), never the proxy's localhost."""
    base = getattr(settings, "SITE_URL", "") or ""
    return f"{base}{path}"


def task_path(task):
    return reverse("task_detail", args=[task.pk])


def _name(user):
    return (user.full_name or user.username) if user else "-"


def _fmt_date(d):
    return d.strftime("%d %b %Y") if d else "-"


def task_details(task):
    """Label/value rows describing a task, used in every task e-mail."""
    return [
        ("Task", f"#{task.pk} · {task.display_title}"),
        ("Project", task.project.name if task.project else "General"),
        ("Priority", (task.priority or "").upper() or "-"),
        ("Status", task.get_status_display()),
        ("Assigned To", _name(task.employee)),
        ("Created By", _name(task.created_by)),
        ("Planned Start", _fmt_date(task.start_plan_date)),
        ("Planned Finish", _fmt_date(task.end_plan_date or (task.deadline and timezone.localtime(task.deadline).date()))),
    ] + ([("Tentative", "Yes — these dates are provisional and may change")] if task.is_tentative else [])


def notify_task(recipient, task, title, message="", *, actor=None, subject=None, headline=None,
                extra=None, icon="📌", accent="#3b82f6", email=True, button="View Task"):
    """
    In-app notification + e-mail about `task` to `recipient`. Skips the person
    who did the action. Returns None if skipped, else whether the e-mail went out.
    """
    if recipient is None or (actor is not None and recipient.pk == actor.pk):
        return None
    html = None
    if email:
        html = render_to_string("task_update_email.html", {
            "recipient": recipient, "task": task, "icon": icon, "accent": accent,
            "headline": headline or title, "message": message,
            "extra": extra or [], "details": task_details(task),
            "task_url": absolute_url(task_path(task)), "button": button,
        })
    return notify(recipient, title, message, url=task_path(task), task=task,
                  email_html=html, email_subject=subject or f"{icon} {title}" if email else None)


def notify_creator(task, actor, title, message="", **kw):
    return notify_task(task.created_by, task, title, message, actor=actor, **kw)


# ---------------------------------------------------------------------------
# Assignment (new task / routed to leader / distributed by leader)
# ---------------------------------------------------------------------------
def send_assignment(task, actor, *, routed=False, distributed=False):
    """Tell whoever now holds the task (e-mail with the full task details + notification)."""
    who = task.employee
    if routed:
        title = f"New team task to distribute: {task.display_title}"
        msg = (f"{_name(task.created_by)} sent this task to your team "
               f"({task.team.title.replace('_', ' ') if task.team else '-'}). Please distribute it to a team member.")
        subject = f"📥 New Team Task To Distribute: {task.display_title}"
    elif distributed:
        title = f"Task assigned to you: {task.display_title}"
        msg = f"{_name(actor)} (team leader) assigned you this task, originally created by {_name(task.created_by)}."
        subject = f"🧭 Task Distributed To You: {task.display_title}"
    else:
        title = f"New task assigned: {task.display_title}"
        msg = f"Assigned by {_name(task.created_by)}."
        subject = f"🚀 New Task Assigned: {task.display_title}"
    if task.is_tentative:
        msg += " The dates are tentative (provisional) and may change."
    html = render_to_string("task_assigned_email.html", {
        "recipient": who, "task": task, "message": msg, "details": task_details(task),
        "distributed_by": actor if distributed else None,
        "task_url": absolute_url(task_path(task)),
        "accept_url": absolute_url(reverse("accept_mission", kwargs={"pk": task.pk})),
    })
    return notify(who, title, msg, url=task_path(task), task=task, email_html=html, email_subject=subject)


def distribute_task(task, actor, new_employee):
    """
    Hand a task to another person (a leader distributing to their team, or a
    supervisor re-assigning). Logs it, tells the new assignee and the creator.
    """
    old = task.employee
    task.employee = new_employee
    task.distributed_by = None if actor.pk == task.created_by_id else actor
    if task.status == "InProgress":
        task.status = "Assigned"
        task.actual_start_date = None
    task.save()
    task.reschedule_requests.filter(status="pending").update(
        status="cancelled", decided_at=timezone.now(),
        decision_note="Cancelled automatically: the task was handed to someone else.")
    log_activity(task, actor, "distributed",
                 f"{_name(actor)} assigned the task from {_name(old)} to {_name(new_employee)}.",
                 _name(old), _name(new_employee))
    mail_ok = send_assignment(task, actor, distributed=task.distributed_by_id is not None)
    notify_creator(task, actor, f"Task distributed: {task.display_title}",
                   f"{_name(actor)} assigned your task to {_name(new_employee)}.",
                   icon="🧭", extra=[("Previous holder", _name(old)), ("New assignee", _name(new_employee)),
                                    ("Distributed by", _name(actor))])
    return mail_ok


# ---------------------------------------------------------------------------
# Status changes, timesheets, edits — always reported to the task creator
# ---------------------------------------------------------------------------
def on_status_change(task, actor, old_status, note="", effective_at=None):
    """Log the change and e-mail + notify the task's creator (no fixed extra recipients)."""
    old_label = dict(Assignement.STATUS_CHOICES).get(old_status, old_status)
    act = log_activity(task, actor, "status", note or "", old_label, task.get_status_display())
    if effective_at is not None:
        act.effective_at = effective_at
        act.save(update_fields=["effective_at"])
    when = (f" It changed on {timezone.localtime(effective_at):%d %b %Y, %H:%M} (entered later)."
            if act.backdated else "")
    creator = task.created_by
    if creator is None or creator.pk == actor.pk:
        return None
    from .utils import get_priority_color, get_status_color
    html = render_to_string("mission_status_update.html", {
        "creator_name": _name(creator),
        "employee_name": _name(task.employee),
        "project_name": task.project.name if task.project else "No Project",
        "priority": (task.priority or "").upper(),
        "priority_color": get_priority_color(task.priority or ""),
        "deadline": timezone.localtime(task.deadline).strftime("%d %B %Y, %I:%M %p") if task.deadline else "-",
        "new_status": task.get_status_display().upper(),
        "status_color": get_status_color(task.get_status_display()),
        "body": task.body,
        "updated_at": timezone.localtime(task.updated_at).strftime("%d %B %Y at %I:%M %p"),
        "mission_detail_url": absolute_url(task_path(task)),
        "note": note + (("\n" if note else "") + when.strip() if when else ""),
    })
    return notify(creator, f"{_name(actor)} set “{task.display_title}” to {task.get_status_display()}",
                  f"Status changed from {old_label} to {task.get_status_display()}.{when}"
                  + (f" Notes: {note}" if note else ""),
                  url=task_path(task), task=task, email_html=html,
                  email_subject=f"🚀 Task Status Updated - {task.display_title}")


# Statuses only a supervisor (creator, leader, manager) may set; the assignee sets the rest.
SUPERVISOR_ONLY_STATUSES = ("Cancelled", "Closed", "Reopened")
# Statuses that need a note explaining why.
NOTE_REQUIRED_STATUSES = ("Pending", "Cancelled", "Reopened")


def status_options(user, task):
    """The statuses `user` may move `task` to (in display order), or [] if none."""
    is_assignee = user.pk == task.employee_id
    supervisor = can_supervise_task(user, task)
    if not (is_assignee or supervisor):
        return []
    return [(value, label) for value, label in Assignement.STATUS_CHOICES
            if supervisor or value not in SUPERVISOR_ONLY_STATUSES]


def parse_status_date(value):
    """'2026-12-17T14:30' (datetime-local) or '2026-12-17' -> aware datetime, or None when empty."""
    from django.utils.dateparse import parse_date, parse_datetime
    value = (value or "").strip()
    if not value:
        return None
    dt = parse_datetime(value)
    if dt is None:
        d = parse_date(value)
        if d is None:
            raise ValueError("The status date is not a valid date.")
        dt = datetime.combine(d, time(12, 0))
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


def change_status(task, actor, new_status, note="", effective_at=None):
    """
    Move a task to `new_status` with an optional note (required for some
    statuses). Sets the actual dates / closed fields, logs it in the history,
    tells the creator and (when someone else changed it) the assignee.
    `effective_at` is when the change really happened (past only) — for people
    who update the status late; the actual dates follow it, not the click.
    Raises PermissionError / ValueError. Returns the old status.
    """
    note = (note or "").strip()
    now = timezone.now()
    if effective_at is None:
        effective_at = now
    if effective_at > now + timedelta(minutes=2):
        raise ValueError("The status date cannot be in the future.")
    if task.created_at and effective_at < task.created_at - timedelta(minutes=1):
        raise ValueError(f"The status date cannot be before the task was created "
                         f"({timezone.localtime(task.created_at):%d %b %Y %H:%M}).")
    eff_day = timezone.localtime(effective_at).date()
    if new_status == "Completed" and task.actual_start_date and eff_day < task.actual_start_date:
        raise ValueError(f"The completion date cannot be before the work started ({task.actual_start_date:%d %b %Y}).")
    allowed = dict(status_options(actor, task))
    if new_status not in dict(Assignement.STATUS_CHOICES):
        raise ValueError("Unknown status.")
    if new_status not in allowed:
        raise PermissionError("You are not allowed to set this status on this task.")
    if new_status == task.status:
        raise ValueError(f"The task is already {task.get_status_display()}.")
    if new_status in NOTE_REQUIRED_STATUSES and not note:
        label = dict(Assignement.STATUS_CHOICES)[new_status]
        raise ValueError(f"Please write a note explaining why the task is set to {label}.")

    old_status = task.status
    today = eff_day
    task.status = new_status
    if new_status == "InProgress" and not task.actual_start_date:
        task.actual_start_date = today
    if new_status == "Completed":
        task.actual_end_date = today
    if new_status == "Closed":
        task.closed_by = actor
        task.closed_at = effective_at
    elif old_status == "Closed":
        task.closed_by = None
        task.closed_at = None
    if new_status in ("Reopened", "Assigned", "InProgress", "Pending"):
        task.actual_end_date = None  # back to open work
    task.save()

    on_status_change(task, actor, old_status, note, effective_at=effective_at)
    if task.employee_id not in (actor.pk, task.created_by_id):
        rows = [("Changed by", _name(actor)), ("Old status", dict(Assignement.STATUS_CHOICES).get(old_status, old_status)),
                ("New status", task.get_status_display())] + ([("Notes", note)] if note else [])
        notify_task(task.employee, task, f"Task set to {task.get_status_display()}: {task.display_title}",
                    f"{_name(actor)} changed the status of your task to {task.get_status_display()}."
                    + (f" Notes: {note}" if note else ""),
                    actor=actor, icon="🔁" if new_status == "Reopened" else "🚦",
                    accent="#dc2626" if new_status in ("Reopened", "Cancelled") else "#3b82f6", extra=rows)
    return old_status


def on_timesheet_logged(entry, actor):
    task = entry.task
    if task is None:
        return None
    desc = (entry.task_description or "").strip()
    log_activity(task, actor, "timesheet",
                 f"{entry.hours}h on {entry.work_date}: {desc[:300]}", "", f"{entry.hours}h")
    return notify_creator(
        task, actor, f"{_name(actor)} logged {entry.hours}h on “{task.display_title}”", desc,
        icon="⏱️", accent="#0ea5e9",
        subject=f"⏱️ Timesheet logged on task - {task.display_title}",
        extra=[("Logged by", _name(actor)), ("Work date", _fmt_date(entry.work_date)),
               ("Hours", str(entry.hours)), ("Entry", entry.title or "-")])


# ---------------------------------------------------------------------------
# Reschedule requests
# ---------------------------------------------------------------------------
def reschedule_approver(task):
    """The leader who distributed the task decides; otherwise the task's creator."""
    if task.distributed_by_id and task.distributed_by_id != task.employee_id:
        return task.distributed_by
    return task.created_by


def reschedule_needs_approval(user, task):
    """The assignee asks; supervisors (creator, distributing leader, managers) change directly."""
    if can_supervise_task(user, task):
        return False
    approver = reschedule_approver(task)
    return user.pk == task.employee_id and approver is not None and approver.pk != user.pk


def apply_reschedule(task, actor, new_start, new_end, reason=""):
    old_end = task.end_plan_date
    task.start_plan_date = new_start
    task.end_plan_date = new_end
    task.deadline = timezone.make_aware(datetime.combine(new_end, time(23, 59)))
    task.save()
    if old_end != new_end:
        log_activity(task, actor, "reschedule", reason, old_end or "-", new_end)
    sync_calendar(task)
    return old_end


def sync_calendar(task, create=False):
    """Push the task to the assignee's Google Calendar (never raises)."""
    from .google_calendar import sync_task_event
    status, message = sync_task_event(task, create=create)
    if status in ("created", "failed"):
        log_activity(task, None, "calendar", message)
    return status, message


def set_tentative(task, actor, value):
    """Creator marks the dates as tentative / confirmed; the assignee is told by e-mail + notification."""
    value = bool(value)
    if task.is_tentative == value:
        return False
    task.is_tentative = value
    task.save(update_fields=["is_tentative", "updated_at"])
    log_activity(task, actor, "tentative", "", "Yes" if not value else "No", "Yes" if value else "No")
    if value:
        title = f"Dates are now tentative: {task.display_title}"
        msg = (f"{_name(actor)} marked the dates of this task as tentative — they are provisional and may change "
               f"(planned {_fmt_date(task.start_plan_date)} → {_fmt_date(task.end_plan_date)}).")
    else:
        title = f"Dates confirmed: {task.display_title}"
        msg = (f"{_name(actor)} confirmed the dates of this task "
               f"(planned {_fmt_date(task.start_plan_date)} → {_fmt_date(task.end_plan_date)}).")
    notify_task(task.employee, task, title, msg, actor=actor, icon="🕓" if value else "📌",
                accent="#a855f7" if value else "#16a34a")
    sync_calendar(task)
    return True


def submit_reschedule(task, user, new_start, new_end, reason=""):
    """
    Returns ("applied", old_end) when `user` may change the dates directly, or
    ("requested", RescheduleRequest) when the change needs approval.
    Raises ValueError (bad input) or PermissionError.
    """
    from .models import RescheduleRequest
    if not can_reschedule_task(user, task):
        raise PermissionError("You are not allowed to reschedule this task.")
    if task.status == "Closed":
        raise ValueError("A closed task cannot be rescheduled.")
    if new_end is None:
        raise ValueError("Choose the new planned finish date.")
    new_start = new_start or task.start_plan_date
    if new_start and new_end < new_start:
        raise ValueError("Planned finish cannot be before planned start.")
    reason = (reason or "").strip()

    if not reschedule_needs_approval(user, task):
        old_end = apply_reschedule(task, user, new_start, new_end, reason)
        if old_end != new_end:
            msg = f"{_name(user)} moved the planned finish from {_fmt_date(old_end)} to {_fmt_date(new_end)}."
            if reason:
                msg += f" Reason: {reason}"
            for person in {task.employee, task.created_by}:
                notify_task(person, task, f"Task rescheduled: {task.display_title}", msg, actor=user,
                            icon="📅", accent="#6366f1")
        return "applied", old_end

    if not reason:
        raise ValueError("Please write the reason for the new date.")
    if task.reschedule_requests.filter(status="pending").exists():
        raise ValueError("A reschedule request for this task is already waiting for a decision.")
    approver = reschedule_approver(task)
    req = RescheduleRequest.objects.create(
        task=task, requested_by=user, approver=approver,
        old_start=task.start_plan_date, old_end=task.end_plan_date,
        new_start=new_start, new_end=new_end, reason=reason)
    log_activity(task, user, "reschedule_request",
                 f"Asked {_name(approver)}: {reason}", task.end_plan_date or "-", new_end)
    rows = [("Requested by", _name(user)), ("Current planned finish", _fmt_date(task.end_plan_date)),
            ("Requested planned finish", _fmt_date(new_end)), ("Reason", reason)]
    notify_task(approver, task, f"Reschedule request: {task.display_title}",
                f"{_name(user)} asks to move the planned finish to {_fmt_date(new_end)}. "
                f"Open the task to approve or reject.",
                icon="🗓️", accent="#f59e0b", extra=rows, button="Review Request",
                subject=f"🗓️ Reschedule Request - {task.display_title}")
    if task.created_by_id != approver.pk:
        notify_task(task.created_by, task, f"Reschedule requested (for your information): {task.display_title}",
                    f"{_name(user)} asked {_name(approver)} (team leader) to move the planned finish to "
                    f"{_fmt_date(new_end)}. The team leader will decide.",
                    actor=user, icon="ℹ️", accent="#64748b", extra=rows,
                    subject=f"ℹ️ Reschedule Requested - {task.display_title}")
    return "requested", req


def decide_reschedule(req, user, approve, note=""):
    """Approve or reject a pending request. Only its approver may decide."""
    if req.status != "pending":
        raise ValueError("This request was already handled.")
    if user.pk != req.approver_id:
        raise PermissionError("Only the person the request was sent to can decide on it.")
    task = req.task
    note = (note or "").strip()
    req.status = "approved" if approve else "rejected"
    req.decided_by = user
    req.decided_at = timezone.now()
    req.decision_note = note
    req.save()
    if approve:
        apply_reschedule(task, user, req.new_start or task.start_plan_date, req.new_end,
                         f"Approved request from {_name(req.requested_by)}: {req.reason}"
                         + (f" — {note}" if note else ""))
    else:
        log_activity(task, user, "reschedule_rejected",
                     f"Rejected request from {_name(req.requested_by)}" + (f": {note}" if note else "."),
                     req.old_end or "-", req.new_end)
    verdict = "approved" if approve else "rejected"
    rows = [("Requested planned finish", _fmt_date(req.new_end)), ("Decision", verdict.capitalize()),
            ("Decided by", _name(user))] + ([("Note", note)] if note else [])
    notify_task(req.requested_by, task, f"Reschedule {verdict}: {task.display_title}",
                (f"Your new planned finish is {_fmt_date(req.new_end)}." if approve
                 else f"The planned finish stays {_fmt_date(task.end_plan_date)}."),
                actor=user, icon="✅" if approve else "⛔", accent="#16a34a" if approve else "#dc2626",
                extra=rows, subject=f"{'✅' if approve else '⛔'} Reschedule {verdict.capitalize()} - {task.display_title}")
    if task.created_by_id not in (user.pk, req.requested_by_id):
        notify_task(task.created_by, task, f"Reschedule {verdict} by {_name(user)}: {task.display_title}",
                    f"{_name(user)} {verdict} {_name(req.requested_by)}'s request to move the planned finish "
                    f"to {_fmt_date(req.new_end)}.",
                    actor=user, icon="ℹ️", accent="#64748b", extra=rows)
    return req


# ---------------------------------------------------------------------------
# Task chat (comments with @mentions)
# ---------------------------------------------------------------------------
def mentionable_users():
    """Everyone who can be @mentioned in a task chat."""
    return CustomUser.objects.filter(is_active=True).order_by("full_name")


def _mention_tokens(users):
    """(lower-case text, user) for every name a mention may use — full name and username, longest first."""
    tokens = []
    for u in users:
        if (u.full_name or "").strip():
            tokens.append((" ".join(u.full_name.split()).lower(), u))
        tokens.append((u.username.lower(), u))
    tokens.sort(key=lambda t: -len(t[0]))
    return tokens


def _is_word(ch):
    return ch.isalnum() or ch == "_"


def scan_mentions(body, users=None):
    """
    [(start, end, user)] for every recognised mention in `body`: "@" followed by
    a person's full name ("@Ahmed Ibrahim") or username ("@aibrahim"),
    case-insensitive. Text after "@" that matches nobody is not a mention.
    """
    text = body or ""
    low = text.lower()
    tokens = _mention_tokens(mentionable_users() if users is None else users)
    found, i = [], 0
    while True:
        i = low.find("@", i)
        if i < 0:
            break
        if i > 0 and (_is_word(low[i - 1]) or low[i - 1] == "@"):
            i += 1
            continue
        for tok, user in tokens:
            end = i + 1 + len(tok)
            if tok and low.startswith(tok, i + 1) and not (end < len(low) and _is_word(low[end])):
                found.append((i, end, user))
                i = end
                break
        else:
            i += 1
    return found


def find_mentions(body):
    """The distinct active users mentioned in `body`."""
    people = {}
    for _, _, user in scan_mentions(body):
        people.setdefault(user.pk, user)
    return list(people.values())


def render_comment(body, mentioned):
    """Escaped comment text with its recognised mentions highlighted and line breaks kept."""
    text = body or ""
    parts, pos = [], 0
    for start, end, _ in scan_mentions(text, list(mentioned)):
        parts.append(str(escape(text[pos:start])))
        parts.append(f'<span class="mention">{escape(text[start:end])}</span>')
        pos = end
    parts.append(str(escape(text[pos:])))
    return mark_safe("".join(parts).replace("\n", "<br>"))


def mention_candidates(task, viewer):
    """
    People for the mention picker, in this order: those on the task (creator,
    assignee, whoever distributed or forwarded it, chat writers, people who
    logged time on it), then the viewer's team, then everyone else.
    Returns [{"id", "n" (name), "u" (username), "e" (e-mail), "g" (group)}].
    """
    from .models import TaskActivity, TaskComment, TimesheetEntry
    on_task = [task.created_by_id, task.employee_id, task.distributed_by_id]
    on_task += list(TaskActivity.objects.filter(task=task).filter(
        Q(kind="distributed") | Q(kind="comment", message__startswith="Transferred from")
    ).values_list("author_id", flat=True))
    on_task += list(TaskComment.objects.filter(task=task).values_list("author_id", flat=True))
    on_task += list(TimesheetEntry.objects.filter(task=task).values_list("user_id", flat=True))
    on_task = set(filter(None, on_task))
    out = {"task": [], "team": [], "others": []}
    for u in mentionable_users().exclude(pk=viewer.pk):
        if u.pk in on_task:
            group = "task"
        elif viewer.team_id and u.team_id == viewer.team_id:
            group = "team"
        else:
            group = "others"
        out[group].append({"id": u.pk, "n": " ".join((u.full_name or u.username).split()),
                           "u": u.username, "e": u.email or "", "g": group})
    return out["task"] + out["team"] + out["others"]


def task_participants(task):
    """People who follow a task's chat: creator, assignee, distributing leader, earlier commenters/mentions."""
    from .models import TaskComment
    people = {u.pk: u for u in (task.created_by, task.employee, task.distributed_by) if u is not None}
    for c in TaskComment.objects.filter(task=task).select_related("author").prefetch_related("mentions"):
        if c.author_id:
            people[c.author_id] = c.author
        for m in c.mentions.all():
            people[m.pk] = m
    return people


def add_comment(task, author, body):
    """
    Post a chat message on a task. Mentioned people get a "mentioned you"
    notification + e-mail; everyone else following the task gets the message
    by notification + e-mail too. Returns (comment, mail_failures).
    """
    from .models import TaskComment
    body = (body or "").strip()
    if not body:
        raise ValueError("Write a message first.")
    if len(body) > 5000:
        raise ValueError("The message is too long (5000 characters at most).")
    followers = task_participants(task)
    comment = TaskComment.objects.create(task=task, author=author, body=body)
    mentioned = find_mentions(body)
    if mentioned:
        comment.mentions.set(mentioned)
    mentioned_ids = {u.pk for u in mentioned}
    for u in mentioned:
        followers.setdefault(u.pk, u)

    failures = 0
    for pk, person in followers.items():
        if pk == author.pk or not person.is_active:
            continue
        if pk in mentioned_ids:
            title = f"{_name(author)} mentioned you on “{task.display_title}”"
            icon, accent = "📣", "#7c3aed"
        else:
            title = f"New message on “{task.display_title}” from {_name(author)}"
            icon, accent = "💬", "#0ea5e9"
        ok = notify_task(person, task, title, body, actor=author, icon=icon, accent=accent,
                         subject=f"{icon} {title}", headline=title, button="Reply in the task",
                         extra=[("From", _name(author))])
        if ok is False:
            failures += 1
    return comment, failures
