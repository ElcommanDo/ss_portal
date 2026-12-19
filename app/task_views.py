"""
Tasks feature (web): task list, task detail page, task sheet, reschedule,
reopen with feedback, transfer, and in-app notifications.
"""
import json
from datetime import datetime, time
from urllib.parse import urlencode
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.db.models import Case, Count, F, IntegerField, Q, Sum, Value, When
from django.db.models.functions import Lower
from django.http import JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from .models import (Assignement, CustomUser, GoogleCalendarLink, Notification, Project, RescheduleRequest,
                     TaskActivity)
from .task_utils import (
    NOTE_REQUIRED_STATUSES, absolute_url, add_comment, can_manage_tasks, can_reschedule_task,
    can_supervise_task, can_view_task, change_status, parse_status_date, decide_reschedule, distribute_task, grouped_members,
    log_activity, mention_candidates, notify, notify_creator, on_status_change, render_comment,
    reschedule_approver, reschedule_needs_approval, send_assignment, set_tentative, status_options,
    submit_reschedule, sync_calendar, team_leader_of, visible_employees, visible_teams,
)
from . import google_calendar


def _is_ajax(request):
    return request.headers.get("x-requested-with") == "XMLHttpRequest"


def _back(request, default="missions_list"):
    nxt = request.POST.get("next") or request.GET.get("next")
    if nxt and nxt.startswith("/"):
        return redirect(nxt)
    return redirect(default)


def _task_url(request, task):
    """Public link for e-mails (settings.SITE_URL — not the proxy's localhost)."""
    return absolute_url(reverse("task_detail", args=[task.pk]))


def _deadline_from(d):
    return timezone.make_aware(datetime.combine(d, time(23, 59)))


def _parse_deadline(value):
    """Accept 'YYYY-MM-DD' or 'YYYY-MM-DDTHH:MM'."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if len(value) <= 10:
        dt = datetime.combine(dt.date(), time(23, 59))
    return timezone.make_aware(dt) if timezone.is_naive(dt) else dt


def _notify_assignment(request, task, routed_to_team=False):
    """In-app notification + e-mail (with the full task details) to whoever now holds the task."""
    return send_assignment(task, request.user, routed=routed_to_team)


def create_task(request, *, employee=None, team=None, title, body, priority, project,
                start_plan, end_plan, deadline=None, tentative=False):
    """
    Create one task. When no employee is chosen but a team is, the task lands
    with that team's leader (who distributes it). Returns (task, error).
    """
    routed = False
    if employee is None:
        if team is None:
            return None, "choose an employee or a team"
        employee = team_leader_of(team)
        if employee is None:
            return None, f"team {team.title} has no leader to receive the task"
        routed = True
    elif team is None:
        team = employee.team

    start_plan = start_plan or timezone.localdate()
    end_plan = end_plan or start_plan
    task = Assignement.objects.create(
        employee=employee,
        team=team,
        title=title,
        body=body or title,
        priority=priority or "medium",
        project=project,
        status="Assigned",
        created_by=request.user,
        deadline=deadline or _deadline_from(end_plan),
        start_plan_date=start_plan,
        end_plan_date=end_plan,
        is_tentative=bool(tentative),
    )
    # The history of every task starts at its creation.
    if routed:
        created_msg = (f"Created by {request.user.full_name} for team {team.title.replace('_', ' ')}"
                       f" (landed with leader {employee.full_name}).")
    else:
        created_msg = f"Created by {request.user.full_name} and assigned to {employee.full_name}."
    if tentative:
        created_msg += " Dates are tentative."
    log_activity(task, request.user, "created", created_msg, "", employee.full_name)
    if routed:
        log_activity(task, request.user, "routed",
                     f"Sent to team {team.title}; landed with leader {employee.full_name}.")
    return task, None


# ---------------------------------------------------------------------------
# Tasks list
# ---------------------------------------------------------------------------
PRIORITY_RANK = Case(When(priority__iexact="high", then=Value(0)), When(priority__iexact="medium", then=Value(1)),
                     When(priority__iexact="low", then=Value(2)), default=Value(3), output_field=IntegerField())
# Status sorts alphabetically by its label (Cancelled, Closed, Complete, In Progress, New, ...).
STATUS_RANK = Case(*[When(status=v, then=Value(i)) for i, (v, _) in
                     enumerate(sorted(Assignement.STATUS_CHOICES, key=lambda c: c[1].lower()))],
                   default=Value(99), output_field=IntegerField())

# column key -> expression (ascending). Clicking a header toggles asc/desc, like Maximo's List view.
SORT_COLUMNS = {
    "id": F("pk"),
    "title": Lower("title"),
    "priority": PRIORITY_RANK,
    "assignee": Lower("employee__full_name"),
    "created_by": Lower("created_by__full_name"),
    "start": F("start_plan_date"),
    "finish": F("end_plan_date"),
    "status": STATUS_RANK,
}
DEFAULT_SORT = "start"   # planned start, nearest first


def sort_tasks(qs, sort_key):
    """Order a task queryset by a column key ("start", "-title"...). Empty dates always go last."""
    key = (sort_key or DEFAULT_SORT).strip()
    desc = key.startswith("-")
    col = key.lstrip("-")
    if col not in SORT_COLUMNS:
        col, desc = DEFAULT_SORT, False
    expr = SORT_COLUMNS[col]
    ordered = expr.desc(nulls_last=True) if desc else expr.asc(nulls_last=True)
    return qs.order_by(ordered, "pk"), ("-" if desc else "") + col


def search_tasks(qs, q):
    """Task number ("12" or "#12") or words in the title / description / project."""
    q = (q or "").strip()
    if not q:
        return qs
    num = q.lstrip("#").strip()
    cond = Q(title__icontains=q) | Q(body__icontains=q) | Q(project__name__icontains=q)
    if num.isdigit():
        cond |= Q(pk=int(num))
    return qs.filter(cond)
NAV_SECTIONS = ("assigned", "created", "forwarded")


def section_queryset(user, section, params, manager=None):
    """
    The ordered tasks of one section of the Tasks page ("assigned", "created",
    "forwarded") for the given filters (q, status, employee, s_<section>).
    Returns (queryset, sort_key) or (None, None) for a section the user doesn't have.
    """
    manager = can_manage_tasks(user) if manager is None else manager
    base = Assignement.objects.select_related("employee", "created_by", "project", "team")
    search = (params.get("q") or "").strip()
    if section == "assigned":
        qs = base.filter(employee=user)
    elif section == "created":
        selected = None
        if manager and params.get("employee"):
            selected = visible_employees(user).filter(pk=params.get("employee")).first()
        qs = base.filter(employee=selected) if selected else base.filter(created_by=user)
        status_filter = params.get("status", "")
        if status_filter == "open":
            qs = qs.filter(status__in=Assignement.OPEN_STATUSES)
        elif status_filter:
            qs = qs.filter(status=status_filter)
    elif section == "forwarded" and manager:
        forwarded_ids = TaskActivity.objects.filter(author=user).filter(
            Q(kind="distributed") | Q(kind="comment", message__startswith="Transferred from")
        ).values("task_id")
        qs = base.filter(Q(distributed_by=user) | Q(pk__in=forwarded_ids)).exclude(employee=user)
    else:
        return None, None
    return sort_tasks(search_tasks(qs, search), params.get(f"s_{section}"))


def nav_query(section, params):
    """Query string that remembers which list (and filters) a task was opened from."""
    keep = {"nav": section}
    for key in ("q", "status", "employee", f"s_{section}"):
        if params.get(key):
            keep[key] = params.get(key)
    return urlencode(keep)


def task_navigation(request, task):
    """Previous / next task in the list the user opened this task from (kept in the session)."""
    params = request.GET
    if params.get("nav") in NAV_SECTIONS:
        request.session["task_nav"] = nav_query(params["nav"], params)
    saved = request.session.get("task_nav")
    if not saved:
        return None
    params = QueryDict(saved)
    section = params.get("nav")
    qs, _ = section_queryset(request.user, section, params)
    if qs is None:
        return None
    ids = list(qs.values_list("pk", flat=True))
    if task.pk not in ids:
        return None
    i = ids.index(task.pk)
    back = {k: v for k, v in params.items() if k != "nav"}

    def url(pk):
        return f"{reverse('task_detail', args=[pk])}?{saved}" if pk else None

    return {
        "position": i + 1, "total": len(ids),
        "prev_url": url(ids[i - 1] if i > 0 else None),
        "next_url": url(ids[i + 1] if i + 1 < len(ids) else None),
        "label": {"assigned": "Assigned to me", "created": "Assigned by me", "forwarded": "Forwarded by me"}[section],
        "back_url": reverse("missions_list") + (f"?{urlencode(back)}" if back else ""),
    }


@login_required
def missions_list(request):
    user = request.user
    manager = can_manage_tasks(user)
    employees = visible_employees(user) if manager else CustomUser.objects.none()
    teams = visible_teams(user)

    if request.method == "POST":
        data = request.POST
        if not manager:
            messages.error(request, "You are not allowed to create tasks.")
            return redirect("missions_list")
        employee = None
        team = None
        if data.get("employee"):
            employee = employees.filter(pk=data.get("employee")).first()
            if employee is None:
                messages.error(request, "You can only assign tasks to people you can see.")
                return redirect("missions_list")
        if data.get("team"):
            team = teams.filter(pk=data.get("team")).first()
        title = (data.get("title") or "").strip()
        if not title:
            messages.error(request, "Title is required.")
            return redirect("missions_list")
        project = Project.objects.filter(pk=data.get("project")).first() if data.get("project") else None
        start_plan = parse_date(data.get("start_plan_date") or "") or None
        end_plan = parse_date(data.get("end_plan_date") or "") or None
        deadline = _parse_deadline(data.get("deadline")) if not end_plan else None
        if deadline and not end_plan:
            end_plan = timezone.localtime(deadline).date()
        task, err = create_task(request, employee=employee, team=team, title=title,
                                body=(data.get("body") or "").strip(), priority=data.get("priority"),
                                project=project, start_plan=start_plan, end_plan=end_plan, deadline=deadline,
                                tentative=data.get("is_tentative") in ("on", "1", "true"))
        if err:
            messages.error(request, f"Task not created: {err}.")
            return redirect("missions_list")
        if not _notify_assignment(request, task, routed_to_team=employee is None):
            messages.warning(request, "Task saved, but the notification e-mail could not be sent.")
        if employee is None:
            messages.success(request, f"Task sent to team {team.title} — it landed with {task.employee.full_name}.")
        else:
            messages.success(request, "Task created successfully.")
        return redirect("missions_list")

    selected_employee = None
    if manager and request.GET.get("employee"):
        selected_employee = employees.filter(pk=request.GET.get("employee")).first()

    status_filter = request.GET.get("status", "")
    search = (request.GET.get("q") or "").strip()
    created_qs, sort_created = section_queryset(user, "created", request.GET, manager)
    assigned_qs, sort_assigned = section_queryset(user, "assigned", request.GET, manager)
    created_page = Paginator(created_qs, 10).get_page(request.GET.get("p_created"))
    assigned_page = Paginator(assigned_qs, 10).get_page(request.GET.get("p_assigned"))

    # Tasks this user handed over (distributed / transferred) to someone else.
    forwarded_page = None
    sort_forwarded = DEFAULT_SORT
    if manager:
        forwarded_qs, sort_forwarded = section_queryset(user, "forwarded", request.GET, manager)
        forwarded_page = Paginator(forwarded_qs, 10).get_page(request.GET.get("p_forwarded"))

    pending_ids = set(RescheduleRequest.objects.filter(status="pending")
                      .values_list("task_id", flat=True))
    for page in filter(None, (created_page, assigned_page, forwarded_page)):
        for t in page:
            t.can_reschedule = can_reschedule_task(user, t)
            t.can_supervise = can_supervise_task(user, t)
            t.reschedule_needs_approval = reschedule_needs_approval(user, t)
            t.has_pending_reschedule = t.pk in pending_ids

    requests_to_decide = (RescheduleRequest.objects.filter(approver=user, status="pending")
                          .select_related("task", "task__project", "requested_by").order_by("created_at"))

    groups = grouped_members(user) if manager else []
    from .google_calendar import is_configured as google_configured
    google_link = GoogleCalendarLink.objects.filter(user=user).first()
    return render(request, "missions_list.html", {
        "is_task_manager": manager,
        "employees": employees.order_by("full_name"),
        "member_groups": groups,
        "teams": teams,
        "selected_employee": selected_employee,
        "status_filter": status_filter,
        "status_choices": Assignement.STATUS_CHOICES,
        "search": search,
        "search_total": (created_page.paginator.count + assigned_page.paginator.count
                         + (forwarded_page.paginator.count if forwarded_page else 0)) if search else None,
        "sorts": {"assigned": sort_assigned, "created": sort_created, "forwarded": sort_forwarded},
        "nav": {sec: nav_query(sec, request.GET) for sec in NAV_SECTIONS},
        "created_tasks_by_me": created_page,
        "assigned_tasks_to_me": assigned_page,
        "forwarded_tasks": forwarded_page,
        "projects": Project.objects.filter(is_active=True).order_by("name"),
        "now": timezone.now(),
        "today": timezone.localdate().isoformat(),
        "requests_to_decide": requests_to_decide,
        "google_link": google_link,
        "google_configured": google_configured(),
    })


# ---------------------------------------------------------------------------
# Task detail page (with all timesheet entries logged against it)
# ---------------------------------------------------------------------------
@login_required
def task_detail(request, task_id):
    task = get_object_or_404(
        Assignement.objects.select_related("employee", "created_by", "project", "team", "closed_by"),
        pk=task_id)
    user = request.user
    if not can_view_task(user, task):
        messages.error(request, "You do not have permission to view this task.")
        return redirect("missions_list")

    entries = (task.timesheet_entries.select_related("user", "project")
               .order_by("-work_date", "-created_at"))
    totals = entries.aggregate(hours=Sum("hours"), n=Count("id"), people=Count("user", distinct=True))
    by_member = (entries.values("user__full_name", "user__username")
                 .annotate(hours=Sum("hours"), n=Count("id")).order_by("-hours"))

    transfer_targets = []
    if user.pk == task.employee_id and can_manage_tasks(user) and task.status not in ("Completed", "Closed"):
        transfer_targets = visible_employees(user, include_self=False).order_by("full_name")

    reschedule_requests = task.reschedule_requests.select_related("requested_by", "approver", "decided_by")
    pending_request = next((r for r in reschedule_requests if r.status == "pending"), None)

    comments = list(task.comments.select_related("author").prefetch_related("mentions"))
    for c in comments:
        c.html = render_comment(c.body, c.mentions.all())

    return render(request, "task_detail.html", {
        "task": task,
        "entries": entries,
        "total_hours": totals["hours"] or Decimal("0"),
        "entries_count": totals["n"],
        "people_count": totals["people"],
        "by_member": by_member,
        "activities": task.activities.select_related("author"),
        "has_created_entry": task.activities.filter(kind="created").exists(),
        "is_creator": user.pk == task.created_by_id,
        "can_reschedule": can_reschedule_task(user, task),
        "can_supervise": can_supervise_task(user, task),
        "is_assignee": user.pk == task.employee_id,
        "transfer_targets": transfer_targets,
        "reschedule_needs_approval": reschedule_needs_approval(user, task),
        "reschedule_approver": reschedule_approver(task),
        "reschedule_requests": reschedule_requests,
        "pending_request": pending_request,
        "can_decide_request": bool(pending_request and pending_request.approver_id == user.pk),
        "now": timezone.now(),
        "status_options": status_options(user, task),
        "note_required_statuses": list(NOTE_REQUIRED_STATUSES),
        "comments": comments,
        "mention_people": mention_candidates(task, user),
        "nav": task_navigation(request, task),
        "status_labels": dict(Assignement.STATUS_CHOICES),
    })


@login_required
@require_POST
def task_set_status(request, task_id):
    """Choose any allowed status from inside the task, with notes."""
    task = get_object_or_404(Assignement.objects.select_related("employee", "created_by"), id=task_id)
    user = request.user
    new_status = request.POST.get("status") or ""
    try:
        old_status = change_status(task, user, new_status, request.POST.get("note"),
                                   effective_at=parse_status_date(request.POST.get("status_at")))
    except PermissionError as exc:
        messages.error(request, str(exc))
        return redirect("task_detail", task_id=task.pk)
    except ValueError as exc:
        messages.warning(request, str(exc))
        return redirect("task_detail", task_id=task.pk)
    messages.success(request, f"Status changed from {dict(Assignement.STATUS_CHOICES).get(old_status, old_status)} "
                              f"to {task.get_status_display()}.")
    if new_status == "InProgress" and user.pk == task.employee_id:
        cal_status, cal_msg = sync_calendar(task, create=True)
        if cal_status == "created":
            messages.info(request, f"📅 {cal_msg}")
        elif cal_status == "failed":
            messages.warning(request, cal_msg)
    return redirect("task_detail", task_id=task.pk)


@login_required
@require_POST
def task_comment(request, task_id):
    """Post a message in the task's chat (@username to mention someone)."""
    task = get_object_or_404(Assignement.objects.select_related("employee", "created_by", "distributed_by"),
                             id=task_id)
    if not can_view_task(request.user, task):
        messages.error(request, "You do not have permission to write on this task.")
        return redirect("missions_list")
    try:
        comment, failures = add_comment(task, request.user, request.POST.get("body"))
    except ValueError as exc:
        messages.warning(request, str(exc))
        return redirect(reverse("task_detail", args=[task.pk]) + "#chat")
    names = ", ".join(u.full_name or u.username for u in comment.mentions.all())
    if failures:
        messages.warning(request, "Message posted, but some e-mails could not be sent.")
    elif names:
        messages.success(request, f"Message posted — {names} {'was' if comment.mentions.count() == 1 else 'were'} notified.")
    return redirect(reverse("task_detail", args=[task.pk]) + "#chat")


@login_required
def task_timesheets(request, task_id):
    """JSON list of the timesheet entries logged against a task (kept for the mobile/legacy callers)."""
    task = get_object_or_404(Assignement, id=task_id)
    if not can_view_task(request.user, task):
        return JsonResponse({"ok": False, "error": "Not authorized."}, status=403)
    entries = task.timesheet_entries.select_related('project', 'user').order_by('-work_date', '-created_at')
    data = [{
        "id": e.id,
        "title": e.title or "-",
        "user": e.user.full_name,
        "project": e.project.name if e.project else "-",
        "work_date": e.work_date.strftime('%Y-%m-%d') if e.work_date else "",
        "hours": str(e.hours),
        "description": e.task_description,
    } for e in entries]
    return JsonResponse({
        "ok": True,
        "task_title": task.display_title,
        "employee": task.employee.full_name,
        "total_hours": str(sum((e.hours for e in entries), Decimal('0'))),
        "entries": data,
    })


# ---------------------------------------------------------------------------
# Status changes by the assignee / edits by the supervisor
# ---------------------------------------------------------------------------
@login_required
def mission_update(request, mission_id):
    if request.method != "POST":
        return redirect("missions_list")
    mission = get_object_or_404(Assignement, id=mission_id)
    user = request.user
    is_assignee = mission.employee_id == user.pk
    supervisor = can_supervise_task(user, mission)

    if not (is_assignee or supervisor):
        messages.error(request, 'You are not authorized to update this task.')
        return _back(request)

    # Supervisor edits (description / priority / assignee / deadline)
    new_assignee = None
    edit_notes = []
    if supervisor and request.POST.get("body") is not None:
        new_body = request.POST.get("body", mission.body).strip() or mission.body
        if new_body != mission.body:
            edit_notes.append("description updated")
            mission.body = new_body
        if request.POST.get("priority") and request.POST["priority"] != mission.priority:
            edit_notes.append(f"priority {mission.priority} → {request.POST['priority']}")
            mission.priority = request.POST["priority"]
        new_emp_id = request.POST.get("employee")
        if new_emp_id and str(new_emp_id) != str(mission.employee_id):
            new_assignee = visible_employees(user).filter(pk=new_emp_id).first()
            if new_assignee is None:
                messages.error(request, "You can only assign tasks to people you can see.")
                return _back(request)
        new_deadline = _parse_deadline(request.POST.get("deadline"))
        if new_deadline and new_deadline != mission.deadline:
            edit_notes.append(f"planned finish → {timezone.localtime(new_deadline).date()}")
            mission.deadline = new_deadline
            mission.end_plan_date = timezone.localtime(new_deadline).date()

    new_status = request.POST.get("status")
    old_status = mission.status
    if new_status and new_status != old_status:
        if new_status == 'Closed':
            messages.error(request, 'Use the Close action to close a task.')
            return _back(request)
        if new_status == 'Reopened':
            messages.error(request, 'Use the Reopen action (with feedback) to reopen a task.')
            return _back(request)
        if new_status not in dict(Assignement.STATUS_CHOICES):
            messages.error(request, 'Unknown status.')
            return _back(request)
        if not is_assignee and not supervisor:
            messages.error(request, 'Only the assignee can change the status.')
            return _back(request)
        mission.status = new_status
        if new_status == 'InProgress' and not mission.actual_start_date:
            mission.actual_start_date = timezone.localdate()
        if new_status == 'Completed':
            mission.actual_end_date = timezone.localdate()
    mission.save()

    if edit_notes:
        log_activity(mission, user, "edit", "; ".join(edit_notes).capitalize() + ".")
        notify_creator(mission, user, f"Task edited: {mission.display_title}",
                       f"{user.full_name} changed: " + "; ".join(edit_notes) + ".", icon="✏️")
    if new_assignee is not None:
        distribute_task(mission, user, new_assignee)

    if new_status and new_status != old_status:
        if on_status_change(mission, user, old_status) is False:
            messages.warning(request, "Status updated, but the e-mail to the task creator could not be sent.")
        messages.success(request, f'Task status updated to: {mission.get_status_display()}')
        if new_status == "InProgress" and is_assignee:
            cal_status, cal_msg = sync_calendar(mission, create=True)
            if cal_status == "created":
                messages.info(request, f"📅 {cal_msg}")
            elif cal_status == "failed":
                messages.warning(request, cal_msg)
    else:
        messages.success(request, 'Task updated.')
    return _back(request)


# ---------------------------------------------------------------------------
# Close / Reopen / Reschedule / Transfer
# ---------------------------------------------------------------------------
@login_required
@require_POST
def task_close(request, task_id):
    task = get_object_or_404(Assignement, id=task_id)
    user = request.user
    if not can_supervise_task(user, task):
        messages.error(request, 'Only the task creator, the team leader or a manager can close this task.')
        return _back(request)
    if task.status != 'Completed':
        messages.error(request, 'Only a task marked Completed can be closed.')
        return _back(request)
    task.status = 'Closed'
    task.closed_by = user
    task.closed_at = timezone.now()
    task.save()
    log_activity(task, user, "closed", "", "Completed", "Closed")
    notify_creator(task, user, f"Task closed: {task.display_title}",
                   f"{user.full_name} reviewed and closed the task.", icon="🔒", accent="#475569")
    messages.success(request, f'Task #{task.id} has been closed.')
    return _back(request)


@login_required
@require_POST
def task_reopen(request, task_id):
    """Reviewer found a problem in a completed task: reopen it with feedback."""
    task = get_object_or_404(Assignement.objects.select_related("employee", "created_by"), id=task_id)
    user = request.user
    if not can_supervise_task(user, task):
        messages.error(request, 'Only the task creator, the team leader or a manager can reopen this task.')
        return _back(request)
    if task.status not in ('Completed', 'Closed'):
        messages.error(request, 'Only a completed (or closed) task can be reopened.')
        return _back(request)
    feedback = (request.POST.get("feedback") or "").strip()
    if not feedback:
        messages.error(request, 'Please write feedback explaining why the task is reopened.')
        return _back(request)

    new_finish = parse_date(request.POST.get("end_plan_date") or "")
    old_status = task.status
    task.status = 'Reopened'
    task.actual_end_date = None
    task.closed_by = None
    task.closed_at = None
    if new_finish:
        task.end_plan_date = new_finish
        task.deadline = _deadline_from(new_finish)
    task.save()
    log_activity(task, user, "reopen", feedback, old_status, "Reopened")

    html = render_to_string("task_reopen_email.html", {
        "task": task, "reviewer": user, "feedback": feedback,
        "task_url": _task_url(request, task),
    })
    sent = notify(task.employee, f"Task reopened: {task.display_title}",
                  f"{user.full_name}: {feedback}", url=reverse("task_detail", args=[task.pk]), task=task,
                  email_html=html, email_subject=f"🔁 Task Reopened - {task.display_title}")
    if task.created_by_id != task.employee_id:
        notify_creator(task, user, f"Task reopened: {task.display_title}",
                       f"{user.full_name} reopened the task for {task.employee.full_name}.",
                       icon="🔁", accent="#dc2626", extra=[("Feedback", feedback)])
    if sent:
        messages.success(request, f"Task reopened and {task.employee.full_name} was notified.")
    else:
        messages.warning(request, "Task reopened and an in-app notification was sent, but the e-mail could not be sent.")
    return _back(request)


@login_required
def task_reschedule(request, task_id):
    """
    Move a task's planned dates.
    - Supervisors (creator, the leader who distributed it, managers) change them directly.
    - The assignee sends a *request*: it goes to the leader who distributed the
      task (the creator only gets an FYI), or straight to the creator when the
      task was assigned directly. Nothing changes until it is approved.
    """
    task = get_object_or_404(Assignement.objects.select_related("employee", "created_by", "distributed_by"),
                             id=task_id)
    user = request.user
    ajax = _is_ajax(request) or request.POST.get("format") == "json"

    def fail(msg, code=400):
        if ajax:
            return JsonResponse({"ok": False, "error": msg}, status=code)
        messages.error(request, msg)
        return _back(request)

    if request.method != "POST":
        return fail("POST required.", 405)

    start_raw = request.POST.get("start_plan_date")
    end_raw = request.POST.get("end_plan_date") or request.POST.get("planned_finish")
    new_start = parse_date(start_raw) if start_raw else None
    new_end = parse_date(end_raw) if end_raw else None
    if end_raw and new_end is None:
        return fail("Invalid planned finish date.")
    if start_raw and new_start is None:
        return fail("Invalid planned start date.")
    try:
        outcome, obj = submit_reschedule(task, user, new_start, new_end, request.POST.get("reason"))
    except PermissionError as exc:
        return fail(str(exc), 403)
    except ValueError as exc:
        return fail(str(exc))

    if outcome == "requested":
        detail = f"Reschedule request sent to {obj.approver.full_name}. The date changes only if they approve."
    else:
        detail = f"Task rescheduled — planned finish is now {task.end_plan_date}."
    if ajax:
        return JsonResponse({
            "ok": True, "outcome": outcome, "detail": detail,
            "start_plan_date": task.start_plan_date.isoformat() if task.start_plan_date else None,
            "end_plan_date": task.end_plan_date.isoformat() if task.end_plan_date else None,
        })
    messages.success(request, detail)
    return _back(request)


@login_required
@require_POST
def reschedule_decide(request, pk):
    """The approver accepts or rejects a reschedule request."""
    req = get_object_or_404(RescheduleRequest.objects.select_related("task", "requested_by", "approver"), pk=pk)
    approve = request.POST.get("decision") == "approve"
    if request.POST.get("decision") not in ("approve", "reject"):
        messages.error(request, "Choose approve or reject.")
        return _back(request)
    try:
        decide_reschedule(req, request.user, approve, request.POST.get("note"))
    except PermissionError as exc:
        messages.error(request, str(exc))
        return _back(request)
    except ValueError as exc:
        messages.warning(request, str(exc))
        return _back(request)
    if approve:
        messages.success(request, f"Approved — the planned finish of “{req.task.display_title}” is now {req.new_end}.")
    else:
        messages.success(request, f"Rejected — {req.requested_by.full_name} was told the date stays the same.")
    return _back(request)


@login_required
@require_POST
def task_transfer(request, task_id):
    """
    A leader/manager holding a task distributes it to someone they can see
    (their own team for leaders). The new assignee gets the task details, the
    creator is told who it went to, and it is written to the task history.
    """
    task = get_object_or_404(Assignement, id=task_id)
    user = request.user
    if not (user.pk == task.employee_id and can_manage_tasks(user)):
        messages.error(request, 'Only a leader or manager holding this task can transfer it.')
        return _back(request)
    if task.status in ('Completed', 'Closed'):
        messages.error(request, 'Completed or closed tasks cannot be transferred.')
        return _back(request)
    new_employee = visible_employees(user, include_self=False).filter(pk=request.POST.get('new_employee')).first()
    if new_employee is None:
        messages.error(request, 'Please choose a member of your team.')
        return _back(request)

    old_employee = task.employee
    if not distribute_task(task, user, new_employee):
        messages.warning(request, "Task distributed, but the e-mail to the new assignee could not be sent.")
    messages.success(request, f'Task #{task.id} distributed from {old_employee.full_name} to {new_employee.full_name}. '
                              f'{task.created_by.full_name} was informed.')
    return _back(request)


# ---------------------------------------------------------------------------
# Task sheet (Excel-like, many rows at once)
# ---------------------------------------------------------------------------
@user_passes_test(can_manage_tasks, login_url=reverse_lazy('home'))
def task_sheet_create(request):
    user = request.user
    employees = visible_employees(user)
    teams = visible_teams(user)
    groups = grouped_members(user)

    if request.method == "POST":
        try:
            payload = json.loads(request.POST.get("payload", "[]"))
        except (ValueError, TypeError):
            messages.error(request, "Could not read the task sheet. Please try again.")
            return redirect('task_sheet_create')
        if not payload:
            messages.warning(request, "No task rows were added to the sheet.")
            return redirect('task_sheet_create')

        allowed_emp = {e.pk: e for e in employees}
        allowed_teams = {t.pk: t for t in teams}
        created = []
        errors = []
        for i, row in enumerate(payload, start=1):
            title = (row.get("title") or "").strip()
            if not title:
                errors.append(f"Row {i}: title is required.")
                continue
            emp_ids = [int(x) for x in (row.get("employee_ids") or []) if str(x).isdigit()]
            emps = [allowed_emp[x] for x in emp_ids if x in allowed_emp]
            team = allowed_teams.get(int(row["team_id"])) if str(row.get("team_id") or "").isdigit() else None
            if not emps and team is None:
                errors.append(f"Row {i}: choose an employee or a team.")
                continue
            project = Project.objects.filter(id=row["project_id"]).first() if row.get("project_id") else None
            start_plan = parse_date(row.get("start_plan_date") or "") or timezone.localdate()
            end_plan = parse_date(row.get("end_plan_date") or "") or start_plan
            if end_plan < start_plan:
                errors.append(f"Row {i}: planned finish is before planned start.")
                continue
            targets = emps or [None]
            for emp in targets:
                task, err = create_task(request, employee=emp, team=team if emp is None else None,
                                        title=title, body=(row.get("description") or "").strip(),
                                        priority=row.get("priority"), project=project,
                                        start_plan=start_plan, end_plan=end_plan,
                                        tentative=bool(row.get("is_tentative")))
                if err:
                    errors.append(f"Row {i}: {err}.")
                else:
                    created.append((task, emp is None))

        if errors:
            messages.warning(request, "Some rows were skipped: " + " | ".join(errors))
        if not created:
            messages.error(request, "No tasks were created. Please check the sheet and try again.")
            return redirect('task_sheet_create')

        # One summary e-mail + in-app notification per receiver
        by_receiver = {}
        for task, routed in created:
            by_receiver.setdefault(task.employee_id, []).append((task, routed))
        for emp_id, items in by_receiver.items():
            receiver = items[0][0].employee
            tasks = [t for t, _ in items]
            routed_n = sum(1 for _, r in items if r)
            title = f"{len(tasks)} new task(s) assigned to you"
            if routed_n:
                title += f" ({routed_n} for your team to distribute)"
            html = render_to_string('task_sheet_notification.html', {
                'employee': receiver, 'assigner': user, 'tasks': tasks,
                'tasks_url': absolute_url(reverse('missions_list')),
            })
            for t, routed in items:
                Notification.objects.create(recipient=receiver, title=f"New task: {t.display_title}",
                                            message=f"From {user.full_name}" + (" — distribute it to your team" if routed else ""),
                                            url=reverse("task_detail", args=[t.pk]), task=t)
            if receiver.email:
                try:
                    send_mail(subject=f"🗂️ {title}", message="", from_email=settings.DEFAULT_FROM_EMAIL,
                              recipient_list=[receiver.email], html_message=html, fail_silently=False)
                except Exception as mail_err:
                    messages.warning(request, f"Tasks for {receiver.username} were saved, but the e-mail failed: {mail_err}")

        messages.success(request, f"Task sheet saved — {len(created)} task(s) created.")
        return redirect('missions_list')

    open_tasks_by_employee = {}
    for t in (Assignement.objects.filter(employee__in=employees, status__in=Assignement.OPEN_STATUSES)
              .order_by("end_plan_date")):
        open_tasks_by_employee.setdefault(t.employee_id, []).append({
            "id": t.id,
            "title": t.display_title[:60],
            "status": t.get_status_display(),
            "start_plan_date": t.start_plan_date.isoformat() if t.start_plan_date else "",
            "end_plan_date": t.end_plan_date.isoformat() if t.end_plan_date else "",
            "url": reverse("task_detail", args=[t.pk]),
        })

    return render(request, 'task_sheet_create.html', {
        "member_groups": groups,
        "teams_data": [{"id": t.pk, "title": t.title.replace("_", " "),
                        "leader": t.team_lead or ""} for t in teams],
        "open_tasks_by_employee": {str(k): v for k, v in open_tasks_by_employee.items()},
        "projects": Project.objects.filter(is_active=True).order_by('name'),
        "today": timezone.localdate().isoformat(),
    })


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
@login_required
def notification_open(request, pk):
    n = get_object_or_404(Notification, pk=pk, recipient=request.user)
    if not n.is_read:
        n.is_read = True
        n.save(update_fields=["is_read"])
    return redirect(n.url or "missions_list")


@login_required
@require_POST
def notifications_read_all(request):
    Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)
    return redirect(request.META.get("HTTP_REFERER") or "home")


# ---------------------------------------------------------------------------
# Tentative dates (task creator only)
# ---------------------------------------------------------------------------
@login_required
@require_POST
def task_tentative(request, task_id):
    task = get_object_or_404(Assignement.objects.select_related("employee", "created_by"), id=task_id)
    if request.user.pk != task.created_by_id:
        messages.error(request, "Only the person who created the task can change its tentative flag.")
        return _back(request)
    value = request.POST.get("is_tentative") in ("on", "1", "true")
    if set_tentative(task, request.user, value):
        messages.success(request, f"“{task.display_title}” is now {'tentative' if value else 'confirmed'} — "
                                  f"{task.employee.full_name} was notified.")
    return _back(request)


# ---------------------------------------------------------------------------
# Google Calendar connection
# ---------------------------------------------------------------------------
@login_required
@require_POST
def google_connect(request):
    """Send the user to Google to choose the account (any e-mail) whose calendar we use."""
    if not google_calendar.is_configured():
        messages.error(request, "Google Calendar is not set up on the server yet. Please contact the administrator.")
        return _back(request)
    request.session["google_next"] = request.POST.get("next") or reverse("missions_list")
    hint = (request.POST.get("google_email") or "").strip()
    return redirect(google_calendar.authorization_url(request, login_hint=hint))


@login_required
def google_callback(request):
    nxt = request.session.pop("google_next", None) or reverse("missions_list")
    if not nxt.startswith("/"):
        nxt = reverse("missions_list")
    if request.GET.get("error"):
        messages.warning(request, "Google Calendar was not connected (access was not granted).")
        return redirect(nxt)
    if not google_calendar.check_state(request, request.GET.get("state")):
        messages.error(request, "The Google sign-in expired or was not started here. Please try again.")
        return redirect(nxt)
    try:
        link = google_calendar.connect_user(request.user, request.GET.get("code", ""))
    except google_calendar.GoogleCalendarError as exc:
        messages.error(request, f"Google Calendar was not connected: {exc}")
        return redirect(nxt)
    messages.success(request, f"📅 Google Calendar connected ({link.google_email}). "
                              f"Tasks you start will be added to it automatically.")
    return redirect(nxt)


@login_required
@require_POST
def google_disconnect(request):
    if google_calendar.disconnect_user(request.user):
        messages.success(request, "Google Calendar disconnected.")
    return _back(request)
