"""
Shared helpers for the Tasks feature: who can see whom, team grouping,
task permissions and notifications (in-app + e-mail).
"""
from django.conf import settings
from django.core.mail import send_mail
from django.db.models import Count, Q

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
    return (user.pk in (task.employee_id, task.created_by_id)
            or has_full_access(user)
            or leads_employee(user, task.employee))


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
