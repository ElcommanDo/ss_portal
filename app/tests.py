import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .api_auth import make_token
from .models import (ActivityType, Assignement, CustomUser, Notification, Project, RescheduleRequest, TaskActivity, TaskComment,
                     Team, Timesheet, TimesheetEntry)
from .task_utils import grouped_members, visible_employees


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   SITE_URL="https://portal.example.com")
class TasksTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tech = Team.objects.create(title="Maximo_Technical", team_lead="Tech Leader")
        cls.func = Team.objects.create(title="Maximo_Functional", team_lead="Func Leader")
        cls.infra = Team.objects.create(title="Infra_Team", team_lead="No Team leader")

        def mk(username, role, team=None, full_name=None, **kw):
            return CustomUser.objects.create_user(
                username, "pw", role=role, full_name=full_name or username.title(), team=team,
                email=f"{username}@example.com", **kw)

        cls.admin = mk("admin1", "admin")
        cls.maximo = mk("maxmgr", "maximo-manager")
        cls.top = mk("top1", "top-manager")
        cls.lead = mk("techlead", "leader", cls.tech, full_name="Tech Leader")
        cls.flead = mk("funclead", "leader", cls.func, full_name="Func Leader")
        cls.eng1 = mk("eng1", "engineer", cls.tech)
        cls.eng2 = mk("eng2", "engineer", cls.tech)
        cls.feng = mk("feng", "engineer", cls.func)
        cls.loner = mk("loner", "engineer", None)
        cls.hidden = mk("abd.mon.sh", "top-manager", None, hide_from_tasks=True)
        cls.project = Project.objects.create(name="P1", is_public=True)

    def task(self, employee, creator=None, status="Assigned", **kw):
        end = kw.pop("end_plan_date", date.today() + timedelta(days=3))
        return Assignement.objects.create(
            employee=employee, created_by=creator or self.admin, title=kw.pop("title", "T"),
            body="b", priority="medium", status=status, end_plan_date=end,
            start_plan_date=date.today(),
            deadline=timezone.make_aware(datetime.combine(end, time(23, 59))), **kw)


class RoleAndVisibilityTests(TasksTestBase):
    def test_maximo_manager_is_full_access_and_staff(self):
        from . import views
        self.assertTrue(views.is_admin(self.maximo))
        self.assertTrue(views.is_top_manager(self.maximo))
        self.assertTrue(self.maximo.is_staff)
        self.assertIn(self.feng, visible_employees(self.maximo))

    def test_leader_sees_only_own_team(self):
        self.assertEqual(set(visible_employees(self.lead)), {self.lead, self.eng1, self.eng2})

    def test_manager_sees_everyone_but_hidden(self):
        people = set(visible_employees(self.top))
        self.assertIn(self.feng, people)
        self.assertIn(self.loner, people)
        self.assertNotIn(self.hidden, people)

    def test_groups_by_team_sorted_by_open_count_with_no_team_last(self):
        self.task(self.eng2)
        self.task(self.eng2)
        self.task(self.eng1, status="Completed")
        groups = grouped_members(self.admin)
        self.assertEqual(groups[-1]["title"], "No Team")
        tech = next(g for g in groups if g["title"] == "Maximo Technical")
        self.assertEqual(tech["members"][0]["id"], self.eng2.id)
        self.assertEqual(tech["members"][0]["open_tasks"], 2)
        self.assertNotIn(self.hidden.id, {m["id"] for g in groups for m in g["members"]})


class TaskPagesTests(TasksTestBase):
    def test_tasks_page_renders_for_leader_scoped(self):
        self.task(self.eng1, creator=self.lead)
        self.client.force_login(self.lead)
        r = self.client.get(reverse("missions_list"))
        self.assertEqual(r.status_code, 200)
        names = {m["name"] for g in r.context["member_groups"] for m in g["members"]}
        self.assertIn("Eng1", names)
        self.assertNotIn("Feng", names)
        self.assertContains(r, "Planned Finish")
        self.assertContains(r, "Created by")

    def test_tasks_page_for_engineer(self):
        self.task(self.eng1)
        self.client.force_login(self.eng1)
        r = self.client.get(reverse("missions_list"))
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.context["is_task_manager"])

    def test_tasks_page_member_filter(self):
        self.task(self.eng1, creator=self.top, title="by top")
        self.client.force_login(self.lead)
        r = self.client.get(reverse("missions_list"), {"employee": self.eng1.id})
        self.assertContains(r, "by top")
        r = self.client.get(reverse("missions_list"), {"employee": self.feng.id})
        self.assertIsNone(r.context["selected_employee"])

    def test_task_detail_lists_team_timesheet_entries(self):
        t = self.task(self.eng1, creator=self.lead)
        ts = Timesheet.objects.create(user=self.eng2, date=date.today())
        TimesheetEntry.objects.create(user=self.eng2, project=self.project, task=t, task_description="did x",
                                      hours=3, work_date=date.today(), time_sheet=ts, title="part 1")
        self.client.force_login(self.lead)
        r = self.client.get(reverse("task_detail", args=[t.id]))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "did x")
        self.assertEqual(r.context["entries_count"], 1)
        self.assertContains(r, "Created by")

    def test_task_detail_forbidden_for_other_team_leader(self):
        t = self.task(self.eng1)
        self.client.force_login(self.flead)
        r = self.client.get(reverse("task_detail", args=[t.id]))
        self.assertRedirects(r, reverse("missions_list"), fetch_redirect_response=False)

    def test_quick_add_without_employee_routes_to_team_leader(self):
        self.client.force_login(self.admin)
        r = self.client.post(reverse("missions_list"), {
            "team": self.tech.id, "title": "Team job", "body": "do", "priority": "high",
            "start_plan_date": date.today().isoformat(), "end_plan_date": date.today().isoformat(),
        })
        self.assertEqual(r.status_code, 302)
        t = Assignement.objects.get(title="Team job")
        self.assertEqual(t.employee, self.lead)
        self.assertEqual(t.team, self.tech)
        self.assertEqual(t.created_by, self.admin)
        self.assertTrue(Notification.objects.filter(recipient=self.lead, task=t).exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.lead.email])

    def test_quick_add_to_team_without_leader_fails(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("missions_list"), {"team": self.infra.id, "title": "X", "end_plan_date": "2026-12-20"})
        self.assertFalse(Assignement.objects.filter(title="X").exists())

    def test_leader_cannot_assign_outside_team(self):
        self.client.force_login(self.lead)
        self.client.post(reverse("missions_list"), {"employee": self.feng.id, "title": "Nope", "end_plan_date": "2026-12-20"})
        self.assertFalse(Assignement.objects.filter(title="Nope").exists())

    def test_task_sheet_rows_employee_and_team(self):
        self.client.force_login(self.admin)
        payload = [
            {"employee_ids": [self.eng1.id, self.eng2.id], "title": "Row A", "start_plan_date": "2026-12-10",
             "end_plan_date": "2026-12-12"},
            {"employee_ids": [], "team_id": self.func.id, "title": "Row B"},
            {"employee_ids": [self.hidden.id], "title": "Hidden row"},
        ]
        self.client.post(reverse("task_sheet_create"), {"payload": json.dumps(payload)})
        self.assertEqual(Assignement.objects.filter(title="Row A").count(), 2)
        self.assertEqual(Assignement.objects.get(title="Row B").employee, self.flead)
        self.assertFalse(Assignement.objects.filter(title="Hidden row").exists())
        self.assertEqual(Assignement.objects.get(title="Row A", employee=self.eng1).end_plan_date, date(2026, 12, 12))

    def test_task_sheet_page_renders(self):
        self.client.force_login(self.lead)
        r = self.client.get(reverse("task_sheet_create"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Planned Start")
        self.assertContains(r, "Planned Finish")
        self.assertNotContains(r, "Start Plan")


class RescheduleReopenTests(TasksTestBase):
    def test_assignee_reschedule_becomes_request_to_creator(self):
        t = self.task(self.eng1, creator=self.lead)
        old_end = t.end_plan_date
        self.client.force_login(self.eng1)
        self.client.post(reverse("task_reschedule", args=[t.id]), {"end_plan_date": "2026-12-30", "reason": "blocked"})
        t.refresh_from_db()
        self.assertEqual(t.end_plan_date, old_end)  # nothing changes until approved
        req = RescheduleRequest.objects.get(task=t)
        self.assertEqual((req.status, req.approver, req.new_end), ("pending", self.lead, date(2026, 12, 30)))
        self.assertTrue(Notification.objects.filter(recipient=self.lead, task=t).exists())
        self.assertTrue(TaskActivity.objects.filter(task=t, kind="reschedule_request").exists())

    def test_leader_can_reschedule_team_members_task(self):
        t = self.task(self.eng1, creator=self.admin)
        self.client.force_login(self.lead)
        r = self.client.post(reverse("task_reschedule", args=[t.id]), {"end_plan_date": "2026-12-25", "format": "json"})
        self.assertTrue(r.json()["ok"])
        self.assertTrue(Notification.objects.filter(recipient=self.eng1, task=t).exists())

    def test_other_engineer_cannot_reschedule(self):
        t = self.task(self.eng1)
        self.client.force_login(self.eng2)
        r = self.client.post(reverse("task_reschedule", args=[t.id]), {"end_plan_date": "2026-12-25", "format": "json"})
        self.assertEqual(r.status_code, 403)

    def test_reopen_completed_task_with_feedback_emails_and_notifies(self):
        t = self.task(self.eng1, creator=self.lead, status="Completed", actual_end_date=date.today())
        self.client.force_login(self.lead)
        self.client.post(reverse("task_reopen", args=[t.id]), {"feedback": "Fix the report totals"})
        t.refresh_from_db()
        self.assertEqual(t.status, "Reopened")
        self.assertIsNone(t.actual_end_date)
        n = Notification.objects.get(recipient=self.eng1, task=t)
        self.assertIn("Fix the report totals", n.message)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.eng1.email])
        self.assertIn("Fix the report totals", mail.outbox[0].alternatives[0][0])

    def test_reopen_requires_feedback_and_completed(self):
        t = self.task(self.eng1, creator=self.lead, status="InProgress")
        self.client.force_login(self.lead)
        self.client.post(reverse("task_reopen", args=[t.id]), {"feedback": "x"})
        t.refresh_from_db()
        self.assertEqual(t.status, "InProgress")
        t.status = "Completed"
        t.save()
        self.client.post(reverse("task_reopen", args=[t.id]), {"feedback": "  "})
        t.refresh_from_db()
        self.assertEqual(t.status, "Completed")

    def test_assignee_cannot_reopen(self):
        t = self.task(self.eng1, status="Completed")
        self.client.force_login(self.eng1)
        self.client.post(reverse("task_reopen", args=[t.id]), {"feedback": "x"})
        t.refresh_from_db()
        self.assertEqual(t.status, "Completed")

    def test_reopened_task_can_be_started_and_completed_again(self):
        t = self.task(self.eng1, status="Reopened")
        self.client.force_login(self.eng1)
        self.client.post(reverse("mission_update", args=[t.id]), {"status": "InProgress"})
        self.client.post(reverse("mission_update", args=[t.id]), {"status": "Completed"})
        t.refresh_from_db()
        self.assertEqual(t.status, "Completed")
        self.assertIsNotNone(t.actual_end_date)

    def test_leader_distributes_team_task_only_within_team(self):
        t = self.task(self.lead, team=self.tech)
        self.client.force_login(self.lead)
        self.client.post(reverse("task_transfer", args=[t.id]), {"new_employee": self.eng2.id})
        t.refresh_from_db()
        self.assertEqual(t.employee, self.eng2)
        t2 = self.task(self.lead)
        self.client.post(reverse("task_transfer", args=[t2.id]), {"new_employee": self.feng.id})
        t2.refresh_from_db()
        self.assertEqual(t2.employee, self.lead)

    def test_supervisor_edit_from_tasks_page(self):
        t = self.task(self.eng1, creator=self.lead)
        self.client.force_login(self.lead)
        self.client.post(reverse("mission_update", args=[t.id]), {"body": "new body", "priority": "high",
                                                                   "employee": self.eng2.id})
        t.refresh_from_db()
        self.assertEqual((t.body, t.priority, t.employee), ("new body", "high", self.eng2))

    def test_notification_bell_open_marks_read(self):
        t = self.task(self.eng1)
        n = Notification.objects.create(recipient=self.eng1, title="hello bell",
                                        url=reverse("task_detail", args=[t.id]))
        self.client.force_login(self.eng1)
        self.assertContains(self.client.get(reverse("missions_list")), "hello bell")
        r = self.client.get(reverse("notification_open", args=[n.id]))
        self.assertRedirects(r, reverse("task_detail", args=[t.id]), fetch_redirect_response=False)
        n.refresh_from_db()
        self.assertTrue(n.is_read)


class TimesheetWithoutStatusTests(TasksTestBase):
    def test_entry_has_no_status_field(self):
        self.assertNotIn("status", [f.name for f in TimesheetEntry._meta.get_fields()])

    def test_add_timesheet_and_lists_and_reports_work(self):
        self.client.force_login(self.eng1)
        self.client.post(reverse("add_timesheet"), {
            "project": self.project.id, "task_description": "work", "task_type": "Delivery", "activity_type": ActivityType.objects.first().pk,
            "work_date_logged": date.today().isoformat(), "start_time": "09:00", "end_time": "11:00",
        })
        entry = TimesheetEntry.objects.get(user=self.eng1)
        self.assertEqual(entry.hours, 2)
        self.assertEqual(self.client.get(reverse("user_timesheets")).status_code, 200)
        self.assertEqual(self.client.get(reverse("my_timesheet_entries", args=[entry.time_sheet_id])).status_code, 200)
        self.client.force_login(self.admin)
        for name, args, params in [
            ("timesheet", [], {}), ("home", [], {}), ("export_csv", [], {}),
            ("project_timesheets", [self.project.id], {}),
            ("timesheet_detail_entries", [entry.time_sheet_id], {}),
            ("reports_status_compliance", [], {}),
            ("reports_employee_activity", [], {"user_pk": self.eng1.id}),
            ("utilization_report", [], {}),
            ("employee_utilization_detail", [self.eng1.id],
             {"start_date": date.today().replace(day=1).isoformat(), "end_date": date.today().isoformat()}),
        ]:
            r = self.client.get(reverse(name, args=args), params)
            self.assertEqual(r.status_code, 200, name)


class ApiTests(TasksTestBase):
    def api(self, user, method, path, data=None):
        h = {"HTTP_AUTHORIZATION": f"Token {make_token(user)}"}
        if method == "get":
            return self.client.get(f"/api/v1/{path}", data or {}, **h)
        return self.client.post(f"/api/v1/{path}", json.dumps(data or {}), content_type="application/json", **h)

    def test_api_status_mapping_and_detail(self):
        t = self.task(self.eng1, creator=self.lead)
        r = self.api(self.eng1, "post", f"missions/{t.id}/status/", {"status": "in_progress"})
        self.assertEqual(r.status_code, 200, r.content)
        t.refresh_from_db()
        self.assertEqual(t.status, "InProgress")
        r = self.api(self.lead, "get", f"missions/{t.id}/")
        self.assertEqual(r.json()["status"], "in_progress")
        self.assertIn("timesheet_entries", r.json())
        self.assertEqual(r.json()["created_by"]["id"], self.lead.id)

    def test_api_reopen_reschedule_notifications(self):
        t = self.task(self.eng1, creator=self.lead, status="Completed")
        r = self.api(self.lead, "post", f"missions/{t.id}/reopen/", {"feedback": "redo"})
        self.assertEqual(r.status_code, 200, r.content)
        r = self.api(self.eng1, "post", f"missions/{t.id}/reschedule/", {"planned_finish": "2026-12-31"})
        self.assertEqual(r.status_code, 400, r.content)  # a request needs a reason
        r = self.api(self.eng1, "post", f"missions/{t.id}/reschedule/", {"planned_finish": "2026-12-31",
                                                                       "reason": "need data"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["outcome"], "requested")
        r = self.api(self.eng1, "get", "notifications/")
        self.assertEqual(r.json()["unread_count"], 1)
        nid = r.json()["results"][0]["id"]
        self.api(self.eng1, "post", f"notifications/{nid}/read/")
        self.assertEqual(self.api(self.eng1, "get", "notifications/").json()["unread_count"], 0)

    def test_api_create_to_team_and_people(self):
        r = self.api(self.admin, "post", "missions/", {"team": self.tech.id, "title": "api team",
                                                         "planned_finish": "2026-12-20"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Assignement.objects.get(title="api team").employee, self.lead)
        r = self.api(self.lead, "get", "missions/people/")
        ids = {m["id"] for g in r.json()["groups"] for m in g["members"]}
        self.assertEqual(ids, {self.lead.id, self.eng1.id, self.eng2.id})

    def test_api_timesheets_have_no_status(self):
        ts = Timesheet.objects.create(user=self.eng1, date=date.today())
        TimesheetEntry.objects.create(user=self.eng1, project=self.project, task_description="d", hours=1,
                                      work_date=date.today(), time_sheet=ts)
        r = self.api(self.eng1, "get", "my/timesheets/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertNotIn("summary_status", r.json()["results"][0])
        r = self.api(self.eng1, "get", f"timesheets/{ts.id}/entries/")
        self.assertEqual(r.status_code, 200, r.content)


class CreatorNotificationTests(TasksTestBase):
    """Item 1 + 2: every change reaches the task creator (only), with public links."""

    def test_status_change_emails_only_the_creator_with_public_link(self):
        t = self.task(self.eng1, creator=self.lead, title="Status job")
        self.client.force_login(self.eng1)
        self.client.post(reverse("mission_update", args=[t.id]), {"status": "InProgress"})
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.lead.email])
        html = mail.outbox[0].alternatives[0][0]
        self.assertIn(f"https://portal.example.com/tasks/{t.id}/", html)
        self.assertNotIn("testserver", html)
        self.assertNotIn("semad", " ".join(mail.outbox[0].to))
        self.assertTrue(Notification.objects.filter(recipient=self.lead, task=t).exists())
        self.assertTrue(TaskActivity.objects.filter(task=t, kind="status", new_value="In Progress").exists())

    def test_creator_changing_own_task_gets_no_mail(self):
        t = self.task(self.eng1, creator=self.eng1)
        self.client.force_login(self.eng1)
        self.client.post(reverse("mission_update", args=[t.id]), {"status": "InProgress"})
        self.assertEqual(len(mail.outbox), 0)

    def test_timesheet_on_task_notifies_creator(self):
        t = self.task(self.eng1, creator=self.lead, title="Logged job")
        self.client.force_login(self.eng1)
        self.client.post(reverse("add_timesheet"), {
            "project": self.project.id, "task_description": "wrote the API", "task_type": "Delivery", "activity_type": ActivityType.objects.first().pk,
            "work_date_logged": date.today().isoformat(), "start_time": "09:00", "end_time": "12:00",
            "task": t.id,
        })
        self.assertEqual(TimesheetEntry.objects.get(user=self.eng1).task, t)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.lead.email])
        self.assertIn("wrote the API", mail.outbox[0].alternatives[0][0])
        self.assertIn("https://portal.example.com/tasks/", mail.outbox[0].alternatives[0][0])
        n = Notification.objects.get(recipient=self.lead, task=t)
        self.assertIn("3", n.title)
        self.assertTrue(TaskActivity.objects.filter(task=t, kind="timesheet").exists())

    def test_timesheet_without_task_sends_nothing(self):
        self.client.force_login(self.eng1)
        self.client.post(reverse("add_timesheet"), {
            "project": self.project.id, "task_description": "misc", "task_type": "Delivery", "activity_type": ActivityType.objects.first().pk,
            "work_date_logged": date.today().isoformat(), "start_time": "09:00", "end_time": "10:00",
        })
        self.assertEqual(len(mail.outbox), 0)

    def test_assignment_email_has_public_view_task_link(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("missions_list"), {"employee": self.eng1.id, "title": "Linked", "project": self.project.id,
                                                    "end_plan_date": "2026-12-20"})
        t = Assignement.objects.get(title="Linked")
        html = mail.outbox[0].alternatives[0][0]
        self.assertIn(f"https://portal.example.com/tasks/{t.id}/", html)
        self.assertIn("P1", html)
        self.assertNotIn("testserver", html)

    def test_leader_edit_notifies_creator(self):
        t = self.task(self.eng1, creator=self.admin)
        self.client.force_login(self.lead)
        self.client.post(reverse("mission_update", args=[t.id]), {"body": "clearer scope", "priority": "medium"})
        self.assertTrue(Notification.objects.filter(recipient=self.admin, task=t, title__startswith="Task edited").exists())
        self.assertTrue(TaskActivity.objects.filter(task=t, kind="edit").exists())


class DistributionTests(TasksTestBase):
    """Item 3: leader distributes a team task — creator and new assignee are told, and it is logged."""

    def test_leader_distribution_notifies_creator_and_assignee(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("missions_list"), {"team": self.tech.id, "title": "Team job",
                                                    "project": self.project.id, "end_plan_date": "2026-12-20"})
        t = Assignement.objects.get(title="Team job")
        mail.outbox.clear()
        self.client.force_login(self.lead)
        self.client.post(reverse("task_transfer", args=[t.id]), {"new_employee": self.eng2.id})
        t.refresh_from_db()
        self.assertEqual((t.employee, t.distributed_by), (self.eng2, self.lead))
        to = sorted(m.to[0] for m in mail.outbox)
        self.assertEqual(to, sorted([self.admin.email, self.eng2.email]))
        eng_mail = next(m for m in mail.outbox if m.to == [self.eng2.email])
        self.assertIn("Team job", eng_mail.alternatives[0][0])
        self.assertIn("P1", eng_mail.alternatives[0][0])
        self.assertIn("Tech Leader", eng_mail.alternatives[0][0])
        self.assertTrue(Notification.objects.filter(recipient=self.admin, task=t, title__startswith="Task distributed").exists())
        self.assertTrue(Notification.objects.filter(recipient=self.eng2, task=t).exists())
        act = TaskActivity.objects.get(task=t, kind="distributed")
        self.assertEqual((act.old_value, act.new_value, act.author), ("Tech Leader", "Eng2", self.lead))
        r = self.client.get(reverse("task_detail", args=[t.id]))
        self.assertContains(r, "Distributed by")


class RescheduleRequestTests(TasksTestBase):
    """Item 5: the assignee asks; the distributing leader (or the creator) decides."""

    def post_request(self, t, user, end="2026-12-28", reason="waiting for client data"):
        self.client.force_login(user)
        return self.client.post(reverse("task_reschedule", args=[t.id]),
                                {"end_plan_date": end, "reason": reason, "format": "json"})

    def test_direct_task_request_goes_to_creator_only(self):
        t = self.task(self.eng1, creator=self.admin)
        r = self.post_request(t, self.eng1)
        self.assertEqual(r.json()["outcome"], "requested")
        req = RescheduleRequest.objects.get(task=t)
        self.assertEqual(req.approver, self.admin)
        self.assertEqual([m.to for m in mail.outbox], [[self.admin.email]])
        self.assertFalse(Notification.objects.filter(recipient=self.lead).exists())  # team leader not involved

    def test_distributed_task_request_goes_to_leader_creator_gets_fyi(self):
        t = self.task(self.lead, creator=self.admin, team=self.tech)
        self.client.force_login(self.lead)
        self.client.post(reverse("task_transfer", args=[t.id]), {"new_employee": self.eng1.id})
        mail.outbox.clear()
        Notification.objects.all().delete()
        self.post_request(t, self.eng1)
        req = RescheduleRequest.objects.get(task=t)
        self.assertEqual(req.approver, self.lead)
        self.assertTrue(Notification.objects.filter(recipient=self.lead, title__startswith="Reschedule request").exists())
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title__contains="for your information").exists())
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), sorted([self.lead.email, self.admin.email]))

        # creator cannot decide — it is the leader's call
        self.client.force_login(self.admin)
        self.client.post(reverse("reschedule_decide", args=[req.id]), {"decision": "approve"})
        req.refresh_from_db()
        self.assertEqual(req.status, "pending")

        # leader approves -> dates change, engineer told, creator gets FYI
        Notification.objects.all().delete()
        self.client.force_login(self.lead)
        self.client.post(reverse("reschedule_decide", args=[req.id]), {"decision": "approve", "note": "ok"})
        req.refresh_from_db()
        t.refresh_from_db()
        self.assertEqual((req.status, req.decided_by), ("approved", self.lead))
        self.assertEqual(t.end_plan_date, date(2026, 12, 28))
        self.assertEqual(timezone.localtime(t.deadline).date(), date(2026, 12, 28))
        self.assertTrue(Notification.objects.filter(recipient=self.eng1, title__startswith="Reschedule approved").exists())
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title__startswith="Reschedule approved").exists())
        self.assertTrue(TaskActivity.objects.filter(task=t, kind="reschedule").exists())

    def test_reject_keeps_dates(self):
        t = self.task(self.eng1, creator=self.lead)
        old_end = t.end_plan_date
        self.post_request(t, self.eng1)
        req = RescheduleRequest.objects.get(task=t)
        self.client.force_login(self.lead)
        self.client.post(reverse("reschedule_decide", args=[req.id]), {"decision": "reject", "note": "no slack left"})
        req.refresh_from_db()
        t.refresh_from_db()
        self.assertEqual(req.status, "rejected")
        self.assertEqual(t.end_plan_date, old_end)
        n = Notification.objects.get(recipient=self.eng1, title__startswith="Reschedule rejected")
        self.assertTrue(TaskActivity.objects.filter(task=t, kind="reschedule_rejected", message__contains="no slack").exists())

    def test_reason_required_and_one_pending_at_a_time(self):
        t = self.task(self.eng1, creator=self.lead)
        r = self.post_request(t, self.eng1, reason="")
        self.assertEqual(r.status_code, 400)
        self.post_request(t, self.eng1)
        r = self.post_request(t, self.eng1, end="2026-12-29")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(RescheduleRequest.objects.filter(task=t).count(), 1)

    def test_creator_reschedules_directly(self):
        t = self.task(self.eng1, creator=self.lead)
        r = self.post_request(t, self.lead, reason="")
        self.assertEqual(r.json()["outcome"], "applied")
        t.refresh_from_db()
        self.assertEqual(t.end_plan_date, date(2026, 12, 28))
        self.assertTrue(Notification.objects.filter(recipient=self.eng1, title__startswith="Task rescheduled").exists())

    def test_tasks_page_shows_project_and_requests_panel(self):
        t = self.task(self.eng1, creator=self.lead, project=self.project, title="Panel job")
        self.post_request(t, self.eng1)
        self.client.force_login(self.lead)
        r = self.client.get(reverse("missions_list"))
        self.assertContains(r, "Reschedule requests waiting for you")
        self.assertContains(r, "project-chip")
        self.assertContains(r, "RESCHEDULE REQUESTED")
        self.client.force_login(self.eng1)
        r = self.client.get(reverse("task_detail", args=[t.id]))
        self.assertContains(r, "Request pending")

    def test_api_request_and_decide(self):
        t = self.task(self.eng1, creator=self.lead)
        h = lambda u: {"HTTP_AUTHORIZATION": f"Token {make_token(u)}"}
        r = self.client.post(f"/api/v1/missions/{t.id}/reschedule/",
                             json.dumps({"planned_finish": "2026-12-27", "reason": "vendor late"}),
                             content_type="application/json", **h(self.eng1))
        self.assertEqual(r.status_code, 201, r.content)
        r = self.client.get("/api/v1/reschedule-requests/", **h(self.lead))
        rid = r.json()["results"][0]["id"]
        r = self.client.post(f"/api/v1/reschedule-requests/{rid}/decide/", json.dumps({"decision": "approve"}),
                             content_type="application/json", **h(self.lead))
        self.assertEqual(r.status_code, 200, r.content)
        t.refresh_from_db()
        self.assertEqual(t.end_plan_date, date(2026, 12, 27))

    def test_api_timesheet_with_task_notifies_creator(self):
        t = self.task(self.eng1, creator=self.lead)
        r = self.client.post("/api/v1/entries/", json.dumps({
            "project": self.project.id, "work_date": date.today().isoformat(), "task_type": "Delivery",
            "task_description": "mobile log", "start_time": "09:00", "end_time": "10:00", "task_id": t.id}),
            content_type="application/json", HTTP_AUTHORIZATION=f"Token {make_token(self.eng1)}")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertTrue(Notification.objects.filter(recipient=self.lead, task=t).exists())


class ForwardedByMeTests(TasksTestBase):
    def test_forwarded_section_lists_tasks_i_transferred(self):
        t = self.task(self.lead, creator=self.admin, team=self.tech, title="Handed over")
        kept = self.task(self.lead, creator=self.admin, title="Still mine")
        other = self.task(self.eng2, creator=self.admin, title="Not mine")
        self.client.force_login(self.lead)
        self.client.post(reverse("task_transfer", args=[t.id]), {"new_employee": self.eng1.id})
        r = self.client.get(reverse("missions_list"))
        self.assertContains(r, "Forwarded by Me")
        forwarded = [x.title for x in r.context["forwarded_tasks"]]
        self.assertEqual(forwarded, ["Handed over"])
        self.assertNotIn(kept.title, forwarded)
        self.assertNotIn(other.title, forwarded)

    def test_forwarded_includes_legacy_transfers_and_hidden_for_engineers(self):
        t = self.task(self.eng1, creator=self.admin, title="Old transfer")
        TaskActivity.objects.create(task=t, author=self.lead, kind="comment",
                                    message="Transferred from Tech Leader to Eng1.")
        self.client.force_login(self.lead)
        r = self.client.get(reverse("missions_list"))
        self.assertEqual([x.title for x in r.context["forwarded_tasks"]], ["Old transfer"])
        self.client.force_login(self.eng1)
        r = self.client.get(reverse("missions_list"))
        self.assertIsNone(r.context["forwarded_tasks"])
        self.assertNotContains(r, "Forwarded by Me")

    def test_task_taken_back_leaves_the_list(self):
        t = self.task(self.lead, creator=self.admin, team=self.tech)
        self.client.force_login(self.lead)
        self.client.post(reverse("task_transfer", args=[t.id]), {"new_employee": self.eng1.id})
        Assignement.objects.filter(pk=t.pk).update(employee=self.lead)
        r = self.client.get(reverse("missions_list"))
        self.assertEqual(len(r.context["forwarded_tasks"]), 0)


class LayoutAndHistoryTests(TasksTestBase):
    def test_section_order_and_teams_collapsed(self):
        self.task(self.eng1, creator=self.lead)
        self.client.force_login(self.lead)
        html = self.client.get(reverse("missions_list")).content.decode()
        a, b, c = html.index(">Assigned to Me<"), html.index("Assigned by Me"), html.index(">Forwarded by Me<")
        self.assertTrue(a < b < c)
        self.assertNotIn("collapse show team-collapse", html)
        self.assertIn('class="collapse team-collapse"', html)

    def test_history_starts_at_creation_and_forwarded_person_sees_all(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("missions_list"), {"team": self.tech.id, "title": "Hist", "end_plan_date": "2026-12-20"})
        t = Assignement.objects.get(title="Hist")
        self.client.force_login(self.lead)
        self.client.post(reverse("task_transfer", args=[t.id]), {"new_employee": self.eng1.id})
        kinds = list(t.activities.order_by("created_at", "id").values_list("kind", flat=True))
        self.assertEqual(kinds[0], "created")
        self.assertIn("distributed", kinds)
        for viewer in (self.admin, self.lead, self.eng1):
            self.client.force_login(viewer)
            r = self.client.get(reverse("task_detail", args=[t.id]))
            self.assertEqual(r.status_code, 200, viewer)
            self.assertContains(r, "Created by Admin1")
            self.assertContains(r, "Distributed")

    def test_anyone_in_history_can_open_task(self):
        t = self.task(self.eng1, creator=self.admin)
        self.client.force_login(self.feng)
        self.assertEqual(self.client.get(reverse("task_detail", args=[t.id])).status_code, 302)
        TaskActivity.objects.create(task=t, author=self.feng, kind="distributed", message="handed over")
        self.assertEqual(self.client.get(reverse("task_detail", args=[t.id])).status_code, 200)

    def test_old_task_without_created_entry_shows_creation(self):
        t = self.task(self.eng1, creator=self.lead)
        self.client.force_login(self.eng1)
        r = self.client.get(reverse("task_detail", args=[t.id]))
        self.assertContains(r, "Created by Tech Leader")


class TentativeTests(TasksTestBase):
    def test_quick_add_tentative_goes_in_email_and_notification(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("missions_list"), {"employee": self.eng1.id, "title": "Tent", "is_tentative": "on",
                                                    "end_plan_date": "2026-12-20"})
        t = Assignement.objects.get(title="Tent")
        self.assertTrue(t.is_tentative)
        self.assertIn("tentative", Notification.objects.get(recipient=self.eng1, task=t).message.lower())
        self.assertIn("provisional", mail.outbox[0].alternatives[0][0])

    def test_default_is_not_tentative(self):
        self.assertFalse(self.task(self.eng1).is_tentative)

    def test_creator_toggles_and_assignee_is_emailed(self):
        t = self.task(self.eng1, creator=self.lead)
        self.client.force_login(self.lead)
        self.client.post(reverse("task_tentative", args=[t.id]), {"is_tentative": "on"})
        t.refresh_from_db()
        self.assertTrue(t.is_tentative)
        self.assertEqual([m.to for m in mail.outbox], [[self.eng1.email]])
        self.assertTrue(Notification.objects.filter(recipient=self.eng1, title__startswith="Dates are now tentative").exists())
        self.client.post(reverse("task_tentative", args=[t.id]), {})  # unchecked -> confirmed
        t.refresh_from_db()
        self.assertFalse(t.is_tentative)
        self.assertEqual(len(mail.outbox), 2)
        self.assertTrue(Notification.objects.filter(recipient=self.eng1, title__startswith="Dates confirmed").exists())
        self.assertEqual(t.activities.filter(kind="tentative").count(), 2)

    def test_only_creator_can_toggle_and_sees_switch(self):
        t = self.task(self.eng1, creator=self.admin)
        self.client.force_login(self.lead)
        self.client.post(reverse("task_tentative", args=[t.id]), {"is_tentative": "on"})
        t.refresh_from_db()
        self.assertFalse(t.is_tentative)
        self.assertNotContains(self.client.get(reverse("task_detail", args=[t.id])), 'id="tentSwitch"')
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("task_detail", args=[t.id])), 'id="tentSwitch"')

    def test_api_tentative(self):
        t = self.task(self.eng1, creator=self.lead)
        h = {"HTTP_AUTHORIZATION": f"Token {make_token(self.lead)}"}
        r = self.client.post(f"/api/v1/missions/{t.id}/tentative/", json.dumps({"is_tentative": True}),
                             content_type="application/json", **h)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["mission"]["is_tentative"])


class _Resp:
    def __init__(self, code, data):
        self.status_code, self._data = code, data

    def json(self):
        return self._data


@override_settings(GOOGLE_OAUTH_CLIENT_ID="cid", GOOGLE_OAUTH_CLIENT_SECRET="secret")
class GoogleCalendarTests(TasksTestBase):
    def connect(self, user, email="me.personal@gmail.com"):
        from unittest import mock
        self.client.force_login(user)
        r = self.client.post(reverse("google_connect"), {"google_email": email, "next": "/missions-list/"})
        self.assertTrue(r["Location"].startswith("https://accounts.google.com/"))
        self.assertIn("login_hint=me.personal%40gmail.com", r["Location"])
        self.assertIn("select_account", r["Location"])
        state = self.client.session["google_oauth_state"]
        with mock.patch("app.google_calendar.requests.post",
                        return_value=_Resp(200, {"access_token": "at", "refresh_token": "rt", "expires_in": 3600})), \
             mock.patch("app.google_calendar.requests.get", return_value=_Resp(200, {"email": email})):
            r = self.client.get(reverse("google_callback"), {"code": "abc", "state": state})
        self.assertRedirects(r, "/missions-list/", fetch_redirect_response=False)

    def test_connect_with_any_google_email(self):
        from .models import GoogleCalendarLink
        self.connect(self.eng1)
        link = GoogleCalendarLink.objects.get(user=self.eng1)
        self.assertEqual(link.google_email, "me.personal@gmail.com")
        self.assertContains(self.client.get(reverse("missions_list")), "me.personal@gmail.com")

    def test_callback_rejects_bad_state(self):
        from .models import GoogleCalendarLink
        self.client.force_login(self.eng1)
        self.client.get(reverse("google_callback"), {"code": "abc", "state": "forged"})
        self.assertFalse(GoogleCalendarLink.objects.filter(user=self.eng1).exists())

    def test_start_adds_event_and_reschedule_updates_it(self):
        from unittest import mock
        self.connect(self.eng1)
        t = self.task(self.eng1, creator=self.lead, project=self.project, title="Cal job", is_tentative=True)
        with mock.patch("app.google_calendar.requests.post", return_value=_Resp(200, {"id": "evt1"})) as post:
            self.client.post(reverse("mission_update", args=[t.id]), {"status": "InProgress"})
        t.refresh_from_db()
        self.assertEqual((t.google_event_id, t.google_event_user), ("evt1", self.eng1))
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["status"], "tentative")
        self.assertIn("Cal job", body["summary"])
        self.assertEqual(body["end"]["date"], (t.end_plan_date + timedelta(days=1)).isoformat())
        self.assertTrue(t.activities.filter(kind="calendar").exists())

        self.client.force_login(self.lead)  # creator reschedules directly -> event moved
        with mock.patch("app.google_calendar.requests.patch", return_value=_Resp(200, {"id": "evt1"})) as patch:
            self.client.post(reverse("task_reschedule", args=[t.id]), {"end_plan_date": "2026-12-29"})
        self.assertEqual(patch.call_args.kwargs["json"]["end"]["date"], "2026-12-30")

    def test_start_without_connection_is_fine(self):
        t = self.task(self.eng1, creator=self.lead)
        self.client.force_login(self.eng1)
        self.client.post(reverse("mission_update", args=[t.id]), {"status": "InProgress"})
        t.refresh_from_db()
        self.assertEqual((t.status, t.google_event_id), ("InProgress", ""))

    def test_google_failure_does_not_block_start(self):
        from unittest import mock
        self.connect(self.eng1)
        t = self.task(self.eng1, creator=self.lead)
        with mock.patch("app.google_calendar.requests.post", return_value=_Resp(500, {})):
            r = self.client.post(reverse("mission_update", args=[t.id]), {"status": "InProgress"}, follow=True)
        t.refresh_from_db()
        self.assertEqual(t.status, "InProgress")
        self.assertContains(r, "Could not update Google Calendar")

    @override_settings(GOOGLE_OAUTH_CLIENT_ID="", GOOGLE_OAUTH_CLIENT_SECRET="")
    def test_not_configured(self):
        self.client.force_login(self.eng1)
        r = self.client.post(reverse("google_connect"), {"google_email": "x@gmail.com"})
        self.assertNotIn("accounts.google.com", r["Location"])
        self.assertContains(self.client.get(reverse("missions_list")), "not set up on the server yet")

    def test_disconnect(self):
        from unittest import mock
        from .models import GoogleCalendarLink
        self.connect(self.eng1)
        with mock.patch("app.google_calendar.requests.post", return_value=_Resp(200, {})):
            self.client.post(reverse("google_disconnect"))
        self.assertFalse(GoogleCalendarLink.objects.filter(user=self.eng1).exists())


class EmailSettingsTests(TasksTestBase):
    url = "/settings/email/"

    def post(self, **data):
        base = {"email": "portal.sender@gmail.com", "app_password": "abcd efgh ijkl mnop", "sender_name": "SS Portal",
                "host": "smtp.gmail.com", "port": "587", "use_tls": "on", "test_to": "admin@example.com", "action": "save"}
        base.update(data)
        return self.client.post(self.url, base)

    def test_only_admins(self):
        self.client.force_login(self.lead)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_password_stored_encrypted_and_spaces_removed(self):
        from .mail_settings import decrypt_password
        from .models import EmailSettings
        self.client.force_login(self.admin)
        self.post()
        cfg = EmailSettings.objects.get()
        self.assertNotIn("abcd", cfg.password_encrypted)
        self.assertEqual(decrypt_password(cfg.password_encrypted), "abcdefghijklmnop")
        self.assertNotContains(self.client.get(self.url), "abcd")
        self.post(app_password="", sender_name="New name")  # empty keeps the saved password
        cfg.refresh_from_db()
        self.assertEqual((cfg.sender_name, decrypt_password(cfg.password_encrypted)), ("New name", "abcdefghijklmnop"))

    def test_new_account_needs_password(self):
        from .models import EmailSettings
        self.client.force_login(self.admin)
        self.post(app_password="")
        self.assertFalse(EmailSettings.objects.exists())

    def test_backend_uses_saved_account(self):
        from unittest import mock
        from django.core.mail import get_connection, send_mail
        self.client.force_login(self.admin)
        self.post()
        conn = get_connection("app.mail_settings.DatabaseSMTPBackend")
        self.assertEqual((conn.host, conn.port, conn.username, conn.password, conn.use_tls),
                         ("smtp.gmail.com", 587, "portal.sender@gmail.com", "abcdefghijklmnop", True))
        with mock.patch("django.core.mail.backends.smtp.EmailBackend._send", return_value=True) as sent, \
             mock.patch("django.core.mail.backends.smtp.EmailBackend.open", return_value=False):
            conn.connection = mock.Mock()
            send_mail("s", "b", "Old <old@gmail.com>", ["x@example.com"], connection=conn)
        self.assertEqual(sent.call_args.args[0].from_email, "SS Portal <portal.sender@gmail.com>")

    def test_failed_test_does_not_switch_on(self):
        import smtplib
        from unittest import mock
        from .models import EmailSettings
        self.client.force_login(self.admin)
        with mock.patch("app.settings_views.send_test_email", side_effect=smtplib.SMTPAuthenticationError(535, b"bad")):
            r = self.post(action="test")
        self.assertFalse(EmailSettings.objects.exists())  # first setup: nothing saved
        self.assertContains(r, "App Password")
        # a working account stays untouched when a changed setting fails its test
        self.post()
        with mock.patch("app.settings_views.send_test_email", side_effect=OSError("refused")):
            self.post(action="test", host="127.0.0.1", port="1")
        cfg = EmailSettings.objects.get()
        self.assertEqual((cfg.host, cfg.port, cfg.is_active, cfg.last_test_ok), ("smtp.gmail.com", 587, True, False))

    def test_successful_test_switches_on(self):
        from unittest import mock
        from .models import EmailSettings
        self.client.force_login(self.admin)
        with mock.patch("app.settings_views.send_test_email") as sent:
            self.post(action="test")
        self.assertEqual(sent.call_args.args[1:], ("abcdefghijklmnop", "admin@example.com"))
        cfg = EmailSettings.objects.get()
        self.assertTrue(cfg.is_active and cfg.last_test_ok)
        self.client.post(self.url, {"action": "disable"})
        cfg.refresh_from_db()
        self.assertFalse(cfg.is_active)


class SortingAndSearchTests(TasksTestBase):
    def _ids(self, resp, key):
        return [t.id for t in resp.context[key]]

    def test_default_order_is_planned_start_nearest_first(self):
        later = self.task(self.eng1, title="later")
        later.start_plan_date = date.today() + timedelta(days=9)
        later.save()
        soon = self.task(self.eng1, title="soon")
        soon.start_plan_date = date.today() + timedelta(days=1)
        soon.save()
        undated = self.task(self.eng1, title="undated")
        undated.start_plan_date = None
        undated.save()
        self.client.force_login(self.eng1)
        resp = self.client.get(reverse("missions_list"))
        self.assertEqual(self._ids(resp, "assigned_tasks_to_me"), [soon.id, later.id, undated.id])
        self.assertContains(resp, 'aria-sort="ascending"')

    def test_header_click_sorts_title_asc_then_desc(self):
        b = self.task(self.eng1, title="Bravo")
        a = self.task(self.eng1, title="alpha")
        c = self.task(self.eng1, title="Charlie")
        self.client.force_login(self.eng1)
        asc = self.client.get(reverse("missions_list"), {"s_assigned": "title"})
        self.assertEqual(self._ids(asc, "assigned_tasks_to_me"), [a.id, b.id, c.id])
        self.assertContains(asc, "s_assigned=-title")  # next click flips to descending
        desc = self.client.get(reverse("missions_list"), {"s_assigned": "-title"})
        self.assertEqual(self._ids(desc, "assigned_tasks_to_me"), [c.id, b.id, a.id])
        bad = self.client.get(reverse("missions_list"), {"s_assigned": "body; drop"})
        self.assertEqual(bad.status_code, 200)

    def test_search_by_task_number_and_title(self):
        t1 = self.task(self.eng1, title="Install server")
        t2 = self.task(self.eng1, title="Write report")
        self.client.force_login(self.eng1)
        by_no = self.client.get(reverse("missions_list"), {"q": f"#{t2.id}"})
        self.assertEqual(self._ids(by_no, "assigned_tasks_to_me"), [t2.id])
        by_word = self.client.get(reverse("missions_list"), {"q": "server"})
        self.assertEqual(self._ids(by_word, "assigned_tasks_to_me"), [t1.id])
        self.assertContains(by_word, f'href="/tasks/{t1.id}/?nav=', html=False)


class StatusWithNotesTests(TasksTestBase):
    def test_labels(self):
        t = self.task(self.eng1)
        self.assertEqual(t.get_status_display(), "New")
        self.assertEqual([l for _, l in Assignement.STATUS_CHOICES],
                         ["New", "In Progress", "Complete", "Cancelled", "Pending", "Closed", "Reopen"])

    def test_assignee_sets_pending_with_required_note(self):
        t = self.task(self.eng1, creator=self.lead)
        self.client.force_login(self.eng1)
        url = reverse("task_set_status", args=[t.id])
        self.client.post(url, {"status": "Pending", "note": ""})
        t.refresh_from_db()
        self.assertEqual(t.status, "Assigned")
        mail.outbox.clear()
        self.client.post(url, {"status": "Pending", "note": "Waiting for client access"})
        t.refresh_from_db()
        self.assertEqual(t.status, "Pending")
        act = t.activities.filter(kind="status").first()
        self.assertEqual(act.message, "Waiting for client access")
        self.assertEqual((act.old_value, act.new_value), ("New", "Pending"))
        self.assertEqual([m.to for m in mail.outbox], [[self.lead.email]])
        self.assertIn("Waiting for client access", mail.outbox[0].alternatives[0][0])

    def test_assignee_cannot_cancel_but_supervisor_can(self):
        t = self.task(self.eng1, creator=self.lead)
        self.client.force_login(self.eng1)
        page = self.client.get(reverse("task_detail", args=[t.id]))
        self.assertNotIn("Cancelled", [v for v, _ in page.context["status_options"]])
        self.client.post(reverse("task_set_status", args=[t.id]), {"status": "Cancelled", "note": "x"})
        t.refresh_from_db()
        self.assertEqual(t.status, "Assigned")

        self.client.force_login(self.lead)
        mail.outbox.clear()
        self.client.post(reverse("task_set_status", args=[t.id]), {"status": "Cancelled", "note": "Client dropped it"})
        t.refresh_from_db()
        self.assertEqual(t.status, "Cancelled")
        self.assertIn([self.eng1.email], [m.to for m in mail.outbox])  # the assignee is told

    def test_close_and_reopen_from_status_card(self):
        t = self.task(self.eng1, creator=self.lead, status="Completed")
        self.client.force_login(self.lead)
        self.client.post(reverse("task_set_status", args=[t.id]), {"status": "Closed"})
        t.refresh_from_db()
        self.assertEqual((t.status, t.closed_by), ("Closed", self.lead))
        self.client.post(reverse("task_set_status", args=[t.id]), {"status": "Reopened", "note": "Fix the totals"})
        t.refresh_from_db()
        self.assertEqual(t.status, "Reopened")
        self.assertIsNone(t.closed_by)

    def test_stranger_cannot_change_status(self):
        t = self.task(self.eng1, creator=self.lead)
        self.client.force_login(self.feng)
        self.client.post(reverse("task_set_status", args=[t.id]), {"status": "InProgress"})
        t.refresh_from_db()
        self.assertEqual(t.status, "Assigned")


class TaskChatTests(TasksTestBase):
    def test_comment_with_mention_notifies_and_emails(self):
        t = self.task(self.eng1, creator=self.lead)
        self.client.force_login(self.eng1)
        mail.outbox.clear()
        resp = self.client.post(reverse("task_comment", args=[t.id]),
                                {"body": "Blocked on the VPN, @feng can you help? cc @nobody"})
        self.assertRedirects(resp, reverse("task_detail", args=[t.id]) + "#chat", fetch_redirect_response=False)
        c = TaskComment.objects.get(task=t)
        self.assertEqual(list(c.mentions.all()), [self.feng])
        recipients = sorted(m.to[0] for m in mail.outbox)
        self.assertEqual(recipients, sorted([self.feng.email, self.lead.email]))  # mentioned + creator, not the author
        feng_mail = next(m for m in mail.outbox if m.to == [self.feng.email])
        self.assertIn("mentioned you", feng_mail.subject)
        self.assertTrue(Notification.objects.filter(recipient=self.feng, task=t).exists())

        # The mentioned person can now open the task and sees the highlighted mention.
        self.client.force_login(self.feng)
        page = self.client.get(reverse("task_detail", args=[t.id]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, '<span class="mention">@feng</span>')

        # Their reply reaches everyone following the task (assignee + creator).
        mail.outbox.clear()
        self.client.post(reverse("task_comment", args=[t.id]), {"body": "On it <b>now</b>"})
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), sorted([self.eng1.email, self.lead.email]))
        page = self.client.get(reverse("task_detail", args=[t.id]))
        self.assertContains(page, "On it &lt;b&gt;now&lt;/b&gt;")

    def test_mention_by_full_name_is_recognised_and_wrong_names_are_not(self):
        from .task_utils import find_mentions, render_comment
        self.assertEqual(find_mentions("Hi @Tech Leader and @func leader, see @Tech Leaderx"), [self.lead, self.flead])
        self.assertEqual(find_mentions("mail me at x@eng1 or @Tech Leeder"), [])
        html = str(render_comment("@Tech Leader <b>", [self.lead]))
        self.assertEqual(html, '<span class="mention">@Tech Leader</span> &lt;b&gt;')

    def test_mention_candidates_order_task_then_team_then_others(self):
        from .task_utils import mention_candidates
        t = self.task(self.eng1, creator=self.flead)
        TimesheetEntry.objects.create(user=self.feng, project=self.project, task=t, hours=1,
                                      work_date=date.today(), task_description="x")
        order = mention_candidates(t, self.eng2)
        groups = [p["g"] for p in order]
        self.assertEqual(groups, sorted(groups, key=["task", "team", "others"].index))
        by_group = {g: {p["u"] for p in order if p["g"] == g} for g in ("task", "team", "others")}
        self.assertEqual(by_group["task"], {"eng1", "funclead", "feng"})
        self.assertEqual(by_group["team"], {"techlead"})          # eng2's team, minus people on the task
        self.assertNotIn("eng2", {p["u"] for p in order})          # never yourself
        self.assertIn("e", order[0])                                # e-mail kept for searching

    def test_stranger_cannot_post(self):
        t = self.task(self.eng1, creator=self.lead)
        self.client.force_login(self.feng)
        self.client.post(reverse("task_comment", args=[t.id]), {"body": "hi"})
        self.assertFalse(TaskComment.objects.exists())

    def test_api_comments_and_set_status(self):
        t = self.task(self.eng1, creator=self.lead)
        h = {"HTTP_AUTHORIZATION": f"Token {make_token(self.eng1)}"}
        r = self.client.post(f"/api/v1/missions/{t.id}/comments/", data=json.dumps({"body": "hello @techlead"}),
                             content_type="application/json", **h)
        self.assertEqual(r.status_code, 201, r.content)
        r = self.client.get(f"/api/v1/missions/{t.id}/comments/", **h)
        self.assertEqual(r.json()["comments"][0]["mentions"][0]["username"], "techlead")
        r = self.client.post(f"/api/v1/missions/{t.id}/set-status/",
                             data=json.dumps({"status": "Pending", "note": "waiting"}),
                             content_type="application/json", **h)
        self.assertEqual(r.status_code, 200, r.content)
        t.refresh_from_db()
        self.assertEqual(t.status, "Pending")


class ActivityTypeTests(TasksTestBase):
    def test_seeded_list(self):
        self.assertEqual(list(ActivityType.objects.values_list("name", flat=True)),
                         ["Delivery", "Preparation", "Learning", "Analysis", "Execution",
                          "Communication", "Documentation", "Testing", "Other"])

    def test_logging_time_requires_and_saves_activity_type(self):
        self.client.force_login(self.eng1)
        base = {"work_date_logged": date.today().isoformat(), "start_time": "09:00", "end_time": "11:00",
                "project": self.project.id, "task_description": "work", "task_type": "Delivery"}
        self.client.post(reverse("add_timesheet"), base)
        self.assertFalse(TimesheetEntry.objects.exists())
        testing = ActivityType.objects.get(name="Testing")
        self.client.post(reverse("add_timesheet"), dict(base, activity_type=testing.pk))
        self.assertEqual(TimesheetEntry.objects.get().activity_type, testing)

    def test_admin_page_edits_list(self):
        self.client.force_login(self.eng1)
        self.assertEqual(self.client.get(reverse("activity_types")).status_code, 403)
        self.client.force_login(self.admin)
        self.client.post(reverse("activity_types"), {"action": "add", "name": "Support"})
        sup = ActivityType.objects.get(name="Support")
        self.client.post(reverse("activity_types"), {"action": "save", "id": sup.pk, "name": "Customer Support",
                                                     "sort_order": 5, "is_active": "on"})
        sup.refresh_from_db()
        self.assertEqual((sup.name, sup.sort_order, sup.is_active), ("Customer Support", 5, True))
        # A type used by entries is switched off, not deleted.
        TimesheetEntry.objects.create(user=self.eng1, project=self.project, task_description="d", hours=1,
                                      work_date=date.today(), activity_type=sup)
        self.client.post(reverse("activity_types"), {"action": "delete", "id": sup.pk})
        sup.refresh_from_db()
        self.assertFalse(sup.is_active)
        other = ActivityType.objects.get(name="Other")
        self.client.post(reverse("activity_types"), {"action": "delete", "id": other.pk})
        self.assertFalse(ActivityType.objects.filter(pk=other.pk).exists())
        # Switched-off types are not offered when logging time.
        self.client.force_login(self.eng1)
        page = self.client.get(reverse("add_timesheet"))
        self.assertNotContains(page, ">Customer Support</option>")
        self.assertContains(page, ">Testing</option>")


from .models import (EvaluationCampaign, EvaluationForm, EvaluationInvite, EvaluationQuestion,  # noqa: E402
                     EvaluationResponse, EvaluationSection)
from .evaluation_utils import audience, score_answers  # noqa: E402


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   SITE_URL="https://portal.example.com")
class EvaluationTests(TasksTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.pmo = Team.objects.create(title="PMO", team_lead="No Team leader")
        cls.pm = CustomUser.objects.create_user("mhossam", "pw", role="admin", full_name="Mohamed Hossam",
                                                team=cls.pmo, email="pm@example.com")
        cls.ceo = CustomUser.objects.create_user("ceo1", "pw", role="ceo", full_name="Ceo", team=cls.tech,
                                                 email="ceo@example.com")
        cls.form = EvaluationForm.objects.get(kind="pm_by_team")

    def generate(self, teams=None):
        self.client.force_login(self.admin)
        teams = teams or [self.tech, self.func]
        self.client.post(reverse("evaluation_generate"), {
            "form": self.form.pk, "subject": self.pm.pk, "period": "Q4 2026",
            "teams": [t.pk for t in teams]})
        return EvaluationCampaign.objects.get()

    def flush(self, campaign):
        """Send the queued e-mails the way the round page does: batch after batch."""
        url = reverse("evaluation_send_batch", args=[campaign.pk])
        for _ in range(50):
            d = self.client.post(url).json()
            if d["done"]:
                return d
        self.fail("queue never emptied")

    def full_answers(self, campaign, score="4"):
        data = {}
        for s in campaign.snapshot["sections"]:
            for q in s["questions"]:
                data[f"q{q['id']}"] = score
        return data

    def test_seeded_form_matches_the_excel(self):
        self.assertEqual(self.form.sections.count(), 5)
        self.assertEqual(self.form.questions.filter(kind="rating").count(), 20)
        self.assertEqual(self.form.questions.filter(kind="text").count(), 3)
        self.assertEqual(sum(s.weight for s in self.form.sections.all()), 100)
        self.assertFalse(EvaluationForm.objects.get(kind="pm_to_resource").is_ready)

    def test_audience_is_members_and_leaders_never_pm_or_ceo(self):
        people = {u.username: leader for u, leader in audience([self.tech, self.func], self.pm)}
        self.assertEqual(set(people), {"techlead", "funclead", "eng1", "eng2", "feng"})
        self.assertTrue(people["techlead"])
        self.assertFalse(people["eng1"])

    def test_generate_sends_personal_links_by_notification_and_email(self):
        mail.outbox.clear()
        c = self.generate()
        self.assertEqual(c.invites.count(), 5)
        self.assertEqual(len(mail.outbox), 0)          # generating only queues the e-mails
        d = self.flush(c)
        self.assertEqual((d["sent"], d["failed"], d["pending"]), (5, 0, 0))
        self.assertEqual(len(mail.outbox), 5)
        self.assertNotIn(self.pm.email, [m.to[0] for m in mail.outbox])
        self.assertNotIn(self.ceo.email, [m.to[0] for m in mail.outbox])
        invite = c.invites.get(user=self.eng1)
        self.assertIn(f"https://portal.example.com/evaluate/{invite.token}/", mail.outbox[0].alternatives[0][0]
                      if mail.outbox[0].to == [self.eng1.email] else
                      next(m for m in mail.outbox if m.to == [self.eng1.email]).alternatives[0][0])
        self.assertTrue(Notification.objects.filter(recipient=self.eng1, url=f"/evaluate/{invite.token}/").exists())

    def test_survey_is_anonymous_and_single_use(self):
        c = self.generate()
        invite = c.invites.get(user=self.eng1)
        url = reverse("evaluation_survey", args=[invite.token])
        self.client.logout()
        page = self.client.get(url)
        self.assertContains(page, "Your answers are anonymous")
        self.assertContains(page, "Mohamed Hossam")
        # Missing answers are refused.
        resp = self.client.post(url, {})
        self.assertContains(resp, "highlighted statement")
        self.assertFalse(EvaluationResponse.objects.exists())
        data = self.full_answers(c, "4")
        first = c.snapshot["sections"][0]["questions"][0]["id"]
        data[f"q{first}"] = "na"
        data[f"c{first}"] = "Never saw it"
        data[f"o{c.snapshot['open_questions'][0]['id']}"] = "Great follow-up"
        self.assertContains(self.client.post(url, data), "Thank you")
        r = EvaluationResponse.objects.get()
        self.assertEqual(r.respondent_group, "member")
        self.assertEqual(r.score_percent, 80)  # all 4s, the N/O one is left out
        self.assertFalse(any(f.name in ("user", "invite") for f in EvaluationResponse._meta.fields))
        invite.refresh_from_db()
        self.assertTrue(invite.submitted)
        self.assertContains(self.client.post(url, data), "Already answered")
        self.assertEqual(EvaluationResponse.objects.count(), 1)

    def test_closed_round_refuses_answers(self):
        c = self.generate()
        c.is_open = False
        c.save()
        invite = c.invites.first()
        self.assertContains(self.client.get(reverse("evaluation_survey", args=[invite.token])), "closed")

    def test_weighted_score_like_the_excel(self):
        c = self.generate()
        answers = {}
        for i, s in enumerate(c.snapshot["sections"]):
            for q in s["questions"]:
                answers[str(q["id"])] = {"score": 5 if i == 1 else 3}  # 25% area at 5, rest at 3
        # 0.25*100 + 0.75*60 = 70
        self.assertEqual(score_answers(c.snapshot, answers), 70)

    def test_results_page_and_pdf(self):
        c = self.generate()
        for i, inv in enumerate(c.invites.all()[:3]):
            self.client.post(reverse("evaluation_survey", args=[inv.token]), self.full_answers(c, str(3 + i % 2)))
        self.client.force_login(self.admin)
        page = self.client.get(reverse("evaluation_campaign", args=[c.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["r"]["answered"], 3)
        self.assertIsNotNone(page.context["r"]["final"])
        pdf = self.client.get(reverse("evaluation_report_pdf", args=[c.pk]))
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF"))

    def test_only_admins_and_never_the_evaluated_person(self):
        c = self.generate()
        self.client.force_login(self.eng1)
        self.assertEqual(self.client.get(reverse("evaluations_home")).status_code, 403)
        self.assertEqual(self.client.get(reverse("evaluation_campaign", args=[c.pk])).status_code, 403)
        self.client.force_login(self.pm)  # an admin, but this is about them
        self.assertEqual(self.client.get(reverse("evaluation_campaign", args=[c.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse("evaluation_report_pdf", args=[c.pk])).status_code, 403)
        self.assertNotContains(self.client.get(reverse("evaluations_home")),
                               f'href="{reverse("evaluation_campaign", args=[c.pk])}"')

    def test_editing_questions_does_not_change_sent_rounds(self):
        c = self.generate()
        self.client.force_login(self.admin)
        url = reverse("evaluation_form_edit", args=[self.form.pk])
        sec = self.form.sections.first()
        self.client.post(url, {"action": "add_question", "kind": "rating", "section": sec.pk, "text": "Plans well"})
        q = EvaluationQuestion.objects.get(text="Plans well")
        self.client.post(url, {"action": "save_question", "id": q.pk, "text": "Plans very well", "order": 1,
                               "is_active": "on", "section": sec.pk})
        q.refresh_from_db()
        self.assertEqual(q.text, "Plans very well")
        self.client.post(url, {"action": "save_section", "id": sec.pk, "title": "Knowledge", "weight": "30",
                               "order": 1})
        sec.refresh_from_db()
        self.assertEqual((sec.title, sec.weight), ("Knowledge", 30))
        self.client.post(url, {"action": "delete_question", "id": q.pk})
        self.assertFalse(EvaluationQuestion.objects.filter(pk=q.pk).exists())
        c.refresh_from_db()
        self.assertEqual(c.snapshot["sections"][0]["title"], "Job knowledge")

    def test_not_ready_form_cannot_be_sent(self):
        self.client.force_login(self.admin)
        other = EvaluationForm.objects.get(kind="pm_to_resource")
        self.client.post(reverse("evaluation_generate"), {"form": other.pk, "subject": self.eng1.pk,
                                                         "period": "Q4", "teams": [self.tech.pk]})
        self.assertFalse(EvaluationCampaign.objects.exists())

    def test_remind_only_pending(self):
        c = self.generate()
        self.flush(c)
        inv = c.invites.get(user=self.eng1)
        self.client.post(reverse("evaluation_survey", args=[inv.token]), self.full_answers(c))
        self.client.force_login(self.admin)
        mail.outbox.clear()
        self.client.post(reverse("evaluation_campaign_action", args=[c.pk]), {"action": "remind"})
        self.flush(c)
        self.assertEqual(len(mail.outbox), 4)
        self.assertNotIn(self.eng1.email, [m.to[0] for m in mail.outbox])

    def test_test_run_sends_only_to_testers(self):
        mail.outbox.clear()
        self.client.force_login(self.admin)
        resp = self.client.post(reverse("evaluation_generate"), {
            "form": self.form.pk, "subject": self.pm.pk, "period": "Q4 2026",
            "teams": [self.tech.pk, self.func.pk], "test_run": "1", "testers": [self.eng1.pk, self.pm.pk]})
        c = EvaluationCampaign.objects.get()
        self.flush(c)
        self.assertTrue(c.is_test)
        self.assertEqual([i.user for i in c.invites.all()], [self.eng1])  # the subject is never a tester
        self.assertEqual([m.to for m in mail.outbox], [[self.eng1.email]])
        self.assertTrue(mail.outbox[0].subject.startswith("📝 [TEST]"))
        self.assertFalse(c.teams.exists())
        self.assertContains(self.client.get(resp.url), "TEST")
        # A test round can be deleted even after it was answered.
        inv = c.invites.get()
        self.client.post(reverse("evaluation_survey", args=[inv.token]), self.full_answers(c))
        self.client.post(reverse("evaluation_campaign_action", args=[c.pk]), {"action": "delete"})
        self.assertFalse(EvaluationCampaign.objects.exists())

    def test_failed_emails_are_recorded_and_only_they_are_resent(self):
        from unittest import mock
        from django.core.mail import get_connection as real_get_connection
        c = self.generate()
        real = real_get_connection()

        class Flaky:
            def open(self): pass
            def close(self): pass
            def send_messages(self, msgs):
                if msgs[0].to == ["feng@example.com"]:
                    raise OSError("550 mailbox unavailable")
                return real.send_messages(msgs)

        mail.outbox.clear()
        with mock.patch("app.evaluation_utils.get_connection", return_value=Flaky()):
            d = self.flush(c)
        self.assertEqual((d["sent"], d["failed"]), (4, 1))
        bad = c.invites.get(email_status="failed")
        self.assertEqual(bad.user, self.feng)
        self.assertIn("550", bad.email_error)
        page = self.client.get(reverse("evaluation_campaign", args=[c.pk]))
        self.assertContains(page, "Resend to the 1 failed")
        self.assertContains(page, "550 mailbox unavailable")
        # Resend goes to the failed person only.
        mail.outbox.clear()
        self.client.post(reverse("evaluation_campaign_action", args=[c.pk]), {"action": "retry_failed"})
        d = self.flush(c)
        self.assertEqual([m.to for m in mail.outbox], [["feng@example.com"]])
        self.assertEqual((d["sent"], d["failed"]), (5, 0))

    def test_mail_server_down_marks_the_batch_failed(self):
        from unittest import mock
        c = self.generate()
        down = mock.Mock()
        down.open.side_effect = OSError("Connection refused")
        with mock.patch("app.evaluation_utils.get_connection", return_value=down):
            d = self.flush(c)
        self.assertEqual((d["sent"], d["failed"]), (0, 5))
        self.assertTrue(all("Connection refused" in e for e in c.invites.values_list("email_error", flat=True)))

    def test_batches_are_small_and_people_without_email_are_flagged(self):
        from .evaluation_utils import send_pending_emails
        CustomUser.objects.filter(pk=self.eng2.pk).update(email="")
        c = self.generate()
        self.assertEqual(c.invites.get(user=self.eng2).email_status, "no_email")
        d = send_pending_emails(c, limit=2)
        self.assertEqual((d["sent"], d["pending"], d["no_email"]), (2, 2, 1))

    def test_people_missed_by_a_cut_off_round_can_be_invited(self):
        c = self.generate()
        c.invites.filter(user__in=[self.eng1, self.feng]).delete()     # as if the request died half-way
        page = self.client.get(reverse("evaluation_campaign", args=[c.pk]))
        self.assertContains(page, "Send to 2 who have no link yet")
        self.client.post(reverse("evaluation_campaign_action", args=[c.pk]), {"action": "invite_missing"})
        self.assertEqual(c.invites.count(), 5)
        self.assertEqual(c.invites.filter(email_status="pending").count(), 5)

    def test_test_run_needs_a_tester(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("evaluation_generate"), {
            "form": self.form.pk, "subject": self.pm.pk, "period": "Q4", "test_run": "1"})
        self.assertFalse(EvaluationCampaign.objects.exists())


class TaskPageTests(TasksTestBase):
    def test_status_card_starts_on_current_status(self):
        t = self.task(self.eng1, creator=self.lead, status="InProgress")
        self.client.force_login(self.eng1)
        page = self.client.get(reverse("task_detail", args=[t.id]))
        self.assertContains(page, '<option value="InProgress" selected>In Progress (current)</option>', html=True)
        self.assertContains(page, "Current status")

    def test_previous_next_follow_the_list_the_task_was_opened_from(self):
        a = self.task(self.eng1, creator=self.lead, title="A", end_plan_date=date.today() + timedelta(days=1))
        b = self.task(self.eng1, creator=self.lead, title="B", end_plan_date=date.today() + timedelta(days=2))
        c = self.task(self.eng1, creator=self.lead, title="C", end_plan_date=date.today() + timedelta(days=3))
        self.task(self.eng2, creator=self.lead, title="not mine")
        self.client.force_login(self.eng1)
        lst = self.client.get(reverse("missions_list"), {"s_assigned": "finish"})
        self.assertContains(lst, f'{reverse("task_detail", args=[b.id])}?nav=assigned&amp;s_assigned=finish')
        page = self.client.get(reverse("task_detail", args=[b.id]), {"nav": "assigned", "s_assigned": "finish"})
        nav = page.context["nav"]
        self.assertEqual((nav["position"], nav["total"]), (2, 3))
        self.assertTrue(nav["prev_url"].startswith(reverse("task_detail", args=[a.id])))
        self.assertTrue(nav["next_url"].startswith(reverse("task_detail", args=[c.id])))
        # Remembered after a form post redirects back without the query string.
        page = self.client.get(reverse("task_detail", args=[c.id]))
        self.assertEqual(page.context["nav"]["position"], 3)
        self.assertIsNone(page.context["nav"]["next_url"])


class TimingStatusDateTimesheetTests(TasksTestBase):
    """Round 7: timing tag apart from the status, status date, log time from a task, no AI bot."""

    def test_timing_is_separate_from_the_status(self):
        past, future = date.today() - timedelta(days=2), date.today() + timedelta(days=2)
        late_open = self.task(self.eng1, creator=self.lead, status="InProgress", title="late", end_plan_date=past)
        self.assertEqual(late_open.timing, "late")
        self.assertEqual(self.task(self.eng1, status="Pending", end_plan_date=future).timing, "not_due")
        self.assertEqual(self.task(self.eng1, status="Completed", end_plan_date=past,
                                   actual_end_date=past - timedelta(days=1)).timing, "in_time")
        self.assertEqual(self.task(self.eng1, status="Closed", end_plan_date=past,
                                   actual_end_date=past + timedelta(days=1)).timing, "late")
        self.assertIsNone(self.task(self.eng1, status="Cancelled", end_plan_date=past).timing)
        # The list shows the real status AND the tag (the tag no longer hides the status).
        self.client.force_login(self.eng1)
        page = self.client.get(reverse("missions_list")).content.decode()
        row = page[page.index(f'#{late_open.id}</a>'):]
        row = row[:row.index("</tr>")]
        self.assertIn("In Progress", row)
        self.assertIn("Late", row)
        self.assertNotIn("OVERDUE", page)

    def test_backdated_status_change_uses_the_real_date(self):
        t = self.task(self.eng1, creator=self.lead, status="InProgress",
                      end_plan_date=date.today() - timedelta(days=1))
        Assignement.objects.filter(pk=t.pk).update(created_at=timezone.now() - timedelta(days=10))
        when = timezone.localtime() - timedelta(days=2)
        self.client.force_login(self.eng1)
        self.client.post(reverse("task_set_status", args=[t.id]),
                         {"status": "Completed", "status_at": when.strftime("%Y-%m-%dT%H:%M")})
        t.refresh_from_db()
        self.assertEqual(t.status, "Completed")
        self.assertEqual(t.actual_end_date, when.date())        # not today
        self.assertEqual(t.timing, "in_time")                    # finished before the planned finish
        act = t.activities.get(kind="status")
        self.assertTrue(act.backdated)
        page = self.client.get(reverse("task_detail", args=[t.id]))
        self.assertContains(page, "entered on")
        self.assertContains(page, 'name="status_at"')

    def test_status_date_cannot_be_future_or_before_creation(self):
        t = self.task(self.eng1, creator=self.lead, status="Assigned")
        self.client.force_login(self.eng1)
        for when in [timezone.localtime() + timedelta(days=1), timezone.localtime() - timedelta(days=30)]:
            self.client.post(reverse("task_set_status", args=[t.id]),
                             {"status": "InProgress", "status_at": when.strftime("%Y-%m-%dT%H:%M")})
            t.refresh_from_db()
            self.assertEqual(t.status, "Assigned")
        # Empty = now (old clients / mobile app keep working).
        self.client.post(reverse("task_set_status", args=[t.id]), {"status": "InProgress"})
        t.refresh_from_db()
        self.assertEqual((t.status, t.actual_start_date), ("InProgress", date.today()))

    def test_log_time_from_the_task_fills_the_form(self):
        other = Project.objects.create(name="Private P", is_public=False, created_by=self.lead)
        t = self.task(self.eng1, creator=self.lead, status="InProgress", title="Fix login", project=other)
        self.client.force_login(self.eng1)
        self.assertContains(self.client.get(reverse("task_detail", args=[t.id])),
                            f'{reverse("add_timesheet")}?task={t.id}')
        form = self.client.get(reverse("add_timesheet"), {"task": t.id})
        self.assertContains(form, f'<option value="{other.id}" selected>', html=False)
        self.assertContains(form, 'value="Fix login"')
        self.assertRegex(form.content.decode(), rf'<option value="{t.id}"[^>]*selected')
        r = self.client.post(reverse("add_timesheet"), {
            "project": other.id, "task": t.id, "back_to_task": "1", "title": "Fix login",
            "task_description": "work", "task_type": "Delivery", "activity_type": ActivityType.objects.first().pk,
            "work_date_logged": date.today().isoformat(), "start_time": "09:00", "end_time": "10:30",
        })
        self.assertRedirects(r, reverse("task_detail", args=[t.id]), fetch_redirect_response=False)
        self.assertEqual(TimesheetEntry.objects.get(task=t).hours, Decimal("1.5"))
        # Someone else's task is not prefilled.
        self.client.force_login(self.eng2)
        self.assertNotContains(self.client.get(reverse("add_timesheet"), {"task": t.id}), "Logging time on task")

    def test_ai_bot_is_gone(self):
        from django.urls import NoReverseMatch
        with self.assertRaises(NoReverseMatch):
            reverse("chatbot")
        self.client.force_login(self.eng1)
        self.assertNotContains(self.client.get(reverse("missions_list")), "floating-chat-btn")
