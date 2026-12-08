"""
Tasks feature (web): task list, task detail page, task sheet, reschedule,
reopen with feedback, transfer, and in-app notifications.
"""
import json
from datetime import datetime, time
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.mail import send_mail
from django.core.paginator import Paginator
from django.db.models import Count, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.html import strip_tags
from django.views.decorators.http import require_POST

from .models import Assignement, CustomUser, Notification, Project
from .task_utils import (
    can_manage_tasks, can_reschedule_task, can_supervise_task, can_view_task,
    grouped_members, log_activity, notify, team_leader_of, visible_employees, visible_teams,
)
from .utils import get_priority_color, get_status_color

STATUS_NOTIFY_EXTRA = ['semad@smartsystemeg.com', 'amustafa@smartsystemeg.com']


def _is_ajax(request):
    return request.headers.get("x-requested-with") == "XMLHttpRequest"


def _back(request, default="missions_list"):
    nxt = request.POST.get("next") or request.GET.get("next")
    if nxt and nxt.startswith("/"):
        return redirect(nxt)
    return redirect(default)


def _task_url(request, task):
    return request.build_absolute_uri(reverse("task_detail", args=[task.pk]))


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


def _send_assignment_email(request, task, recipient, subject):
    html = render_to_string('mission_notification.html', {
        'employee': recipient.full_name,
        'project': task.project.name if task.project else 'General',
        'priority': task.priority,
        'deadline': task.deadline,
        'body': task.body,
        'accept_url': request.build_absolute_uri(reverse('accept_mission', kwargs={'pk': task.pk})),
    })
    return html, subject


def _notify_assignment(request, task, routed_to_team=False):
    """In-app notification + e-mail to whoever now holds the task."""
    who = task.employee
    if routed_to_team:
        title = f"New team task for {task.team.title.replace('_', ' ')}: {task.display_title}"
        msg = (f"{task.created_by.full_name} sent a task to your team. "
               f"Please distribute it to a team member.")
        subject = f"📥 New Team Task To Distribute: {task.display_title}"
    else:
        title = f"New task assigned: {task.display_title}"
        msg = f"Assigned by {task.created_by.full_name}. Planned finish: {task.end_plan_date or task.deadline:%Y-%m-%d}."
        subject = f"🚀 New Task Assigned: {task.display_title}"
    html, subject = _send_assignment_email(request, task, who, subject)
    return notify(who, title, msg, url=reverse("task_detail", args=[task.pk]), task=task,
                  email_html=html, email_subject=subject)


def create_task(request, *, employee=None, team=None, title, body, priority, project,
                start_plan, end_plan, deadline=None):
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
    )
    if routed:
        log_activity(task, request.user, "routed",
                     f"Sent to team {team.title}; landed with leader {employee.full_name}.")
    return task, None


# ---------------------------------------------------------------------------
# Tasks list
# ---------------------------------------------------------------------------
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
                                project=project, start_plan=start_plan, end_plan=end_plan, deadline=deadline)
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

    base = Assignement.objects.select_related("employee", "created_by", "project", "team")
    if selected_employee:
        created_qs = base.filter(employee=selected_employee)
    else:
        created_qs = base.filter(created_by=user)
    status_filter = request.GET.get("status", "")
    if status_filter == "open":
        created_qs = created_qs.filter(status__in=Assignement.OPEN_STATUSES)
    elif status_filter:
        created_qs = created_qs.filter(status=status_filter)
    created_qs = created_qs.order_by("-created_at")
    assigned_qs = base.filter(employee=user).order_by("-created_at")

    created_page = Paginator(created_qs, 10).get_page(request.GET.get("p_created"))
    assigned_page = Paginator(assigned_qs, 10).get_page(request.GET.get("p_assigned"))

    for page in (created_page, assigned_page):
        for t in page:
            t.can_reschedule = can_reschedule_task(user, t)
            t.can_supervise = can_supervise_task(user, t)

    groups = grouped_members(user) if manager else []
    return render(request, "missions_list.html", {
        "is_task_manager": manager,
        "employees": employees.order_by("full_name"),
        "member_groups": groups,
        "teams": teams,
        "selected_employee": selected_employee,
        "status_filter": status_filter,
        "created_tasks_by_me": created_page,
        "assigned_tasks_to_me": assigned_page,
        "projects": Project.objects.filter(is_active=True).order_by("name"),
        "now": timezone.now(),
        "today": timezone.localdate().isoformat(),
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

    return render(request, "task_detail.html", {
        "task": task,
        "entries": entries,
        "total_hours": totals["hours"] or Decimal("0"),
        "entries_count": totals["n"],
        "people_count": totals["people"],
        "by_member": by_member,
        "activities": task.activities.select_related("author")[:50],
        "can_reschedule": can_reschedule_task(user, task),
        "can_supervise": can_supervise_task(user, task),
        "is_assignee": user.pk == task.employee_id,
        "transfer_targets": transfer_targets,
        "now": timezone.now(),
    })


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
    if supervisor and request.POST.get("body") is not None:
        mission.body = request.POST.get("body", mission.body).strip() or mission.body
        if request.POST.get("priority"):
            mission.priority = request.POST["priority"]
        new_emp_id = request.POST.get("employee")
        if new_emp_id and str(new_emp_id) != str(mission.employee_id):
            new_emp = visible_employees(user).filter(pk=new_emp_id).first()
            if new_emp is None:
                messages.error(request, "You can only assign tasks to people you can see.")
                return _back(request)
            mission.employee = new_emp
            notify(new_emp, f"Task assigned to you: {mission.display_title}",
                   f"Re-assigned by {user.full_name}.", url=reverse("task_detail", args=[mission.pk]),
                   task=mission)
        new_deadline = _parse_deadline(request.POST.get("deadline"))
        if new_deadline:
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

    if new_status and new_status != old_status:
        context = {
            'creator_name': mission.created_by.full_name or mission.created_by.username,
            'employee_name': mission.employee.full_name or mission.employee.username,
            'project_name': mission.project.name if mission.project else 'No Project',
            'priority': (mission.priority or '').upper(),
            'priority_color': get_priority_color(mission.priority or ''),
            'deadline': mission.deadline.strftime("%d %B %Y, %I:%M %p"),
            'new_status': mission.get_status_display().upper(),
            'status_color': get_status_color(mission.get_status_display()),
            'body': mission.body,
            'updated_at': timezone.localtime(mission.updated_at).strftime("%d %B %Y at %I:%M %p"),
            'mission_detail_url': _task_url(request, mission),
        }
        html_message = render_to_string('mission_status_update.html', context)
        Notification.objects.create(
            recipient=mission.created_by,
            title=f"{mission.employee.full_name} set “{mission.display_title}” to {mission.get_status_display()}",
            url=reverse("task_detail", args=[mission.pk]), task=mission)
        recipients = [mission.created_by.email] if mission.created_by.email else []
        recipients += STATUS_NOTIFY_EXTRA
        try:
            send_mail(
                subject=f"🚀 Task Status Updated - {mission.display_title}",
                message=strip_tags(html_message),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=recipients,
                html_message=html_message,
                fail_silently=False,
            )
        except Exception as mail_err:
            messages.warning(request, f"Status updated, but the notification e-mail failed to send: {mail_err}")
        messages.success(request, f'Task status updated to: {mission.get_status_display()}')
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
    if not can_supervise_task(request.user, task):
        messages.error(request, 'Only the task creator, the team leader or a manager can close this task.')
        return _back(request)
    if task.status != 'Completed':
        messages.error(request, 'Only a task marked Completed can be closed.')
        return _back(request)
    task.status = 'Closed'
    task.closed_by = request.user
    task.closed_at = timezone.now()
    task.save()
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
    if sent:
        messages.success(request, f"Task reopened and {task.employee.full_name} was notified.")
    else:
        messages.warning(request, "Task reopened and an in-app notification was sent, but the e-mail could not be sent.")
    return _back(request)


@login_required
def task_reschedule(request, task_id):
    """
    Change a task's planned finish (and optionally planned start). Allowed for
    the assignee on their own task, the creator, the assignee's team leader,
    and managers/admins.
    """
    task = get_object_or_404(Assignement.objects.select_related("employee", "created_by"), id=task_id)
    user = request.user
    ajax = _is_ajax(request) or request.POST.get("format") == "json"

    def fail(msg, code=400):
        if ajax:
            return JsonResponse({"ok": False, "error": msg}, status=code)
        messages.error(request, msg)
        return _back(request)

    if request.method != "POST":
        return fail("POST required.", 405)
    if not can_reschedule_task(user, task):
        return fail("You are not allowed to reschedule this task.", 403)
    if task.status == 'Closed':
        return fail("A closed task cannot be rescheduled.")

    start_raw = request.POST.get("start_plan_date")
    end_raw = request.POST.get("end_plan_date") or request.POST.get("planned_finish")
    new_start = parse_date(start_raw) if start_raw else task.start_plan_date
    new_end = parse_date(end_raw) if end_raw else None
    if end_raw and new_end is None:
        return fail("Invalid planned finish date.")
    if start_raw and new_start is None:
        return fail("Invalid planned start date.")
    if new_end is None:
        new_end = task.end_plan_date
    if new_start and new_end and new_end < new_start:
        return fail("Planned finish cannot be before planned start.")

    old_end = task.end_plan_date
    task.start_plan_date = new_start
    if new_end:
        task.end_plan_date = new_end
        task.deadline = _deadline_from(new_end)
    task.save()

    reason = (request.POST.get("reason") or "").strip()
    if old_end != task.end_plan_date:
        log_activity(task, user, "reschedule", reason, old_end or "-", task.end_plan_date)
        # tell the other side
        target = task.created_by if user.pk == task.employee_id else task.employee
        if target and target.pk != user.pk:
            msg = f"{user.full_name} moved the planned finish from {old_end or '-'} to {task.end_plan_date}."
            if reason:
                msg += f" Reason: {reason}"
            notify(target, f"Task rescheduled: {task.display_title}", msg,
                   url=reverse("task_detail", args=[task.pk]), task=task)

    if ajax:
        return JsonResponse({
            "ok": True,
            "start_plan_date": task.start_plan_date.isoformat() if task.start_plan_date else None,
            "end_plan_date": task.end_plan_date.isoformat() if task.end_plan_date else None,
        })
    messages.success(request, f"Task rescheduled — planned finish is now {task.end_plan_date}.")
    return _back(request)


@login_required
@require_POST
def task_transfer(request, task_id):
    """A leader/manager holding a task hands it to someone they can see (their team for leaders)."""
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
    task.employee = new_employee
    if task.status == 'InProgress':
        task.status = 'Assigned'
        task.actual_start_date = None
    task.save()
    log_activity(task, user, "comment", f"Transferred from {old_employee.full_name} to {new_employee.full_name}.")
    html, subject = _send_assignment_email(request, task, new_employee,
                                           f"🔄 Task Transferred To You: {task.display_title}")
    notify(new_employee, f"Task assigned to you: {task.display_title}",
           f"Handed over by {user.full_name}.", url=reverse("task_detail", args=[task.pk]), task=task,
           email_html=html, email_subject=subject)
    messages.success(request, f'Task #{task.id} transferred from {old_employee.full_name} to {new_employee.full_name}.')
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
                                        start_plan=start_plan, end_plan=end_plan)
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
                'tasks_url': request.build_absolute_uri(reverse('missions_list')),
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
