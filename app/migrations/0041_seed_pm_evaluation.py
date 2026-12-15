"""Seed the two evaluation forms. The PM form's questions come from PM_Evaluation_*.xlsx."""
from decimal import Decimal

from django.db import migrations

PM_SECTIONS = [
    ("Job knowledge", "20", [
        "Understands the project scope, objectives and deliverables",
        "Has enough technical knowledge to follow discussions and challenges",
        "Applies sound project management practices (planning, risk, change control)",
        "Sets realistic timelines and priorities with the team's input",
    ]),
    ("Customer needs and negotiation", "25", [
        "Captures and clarifies customer requirements accurately",
        "Manages customer expectations without over-committing the team",
        "Negotiates scope, timeline and resource changes effectively",
        "Handles escalations and conflicts with the customer constructively",
    ]),
    ("Availability and commitment", "20", [
        "Is reachable when the team needs decisions or support",
        "Follows up on actions and open issues until closure",
        "Stays engaged through all project phases, including handover",
        "Takes ownership of problems and removes blockers promptly",
    ]),
    ("Running meetings", "15", [
        "Shares a clear agenda and invites the right people",
        "Keeps meetings focused and on time",
        "Encourages input and drives the group to decisions",
        "Sends minutes with owners and due dates promptly",
    ]),
    ("Communication skills", "20", [
        "Communicates clearly, both verbally and in writing",
        "Keeps the team informed of status, changes and risks in time",
        "Listens to technical concerns and responds to them",
        "Gives feedback respectfully and professionally",
    ]),
]
PM_OPEN = [
    "What did the project manager do best?",
    "What is the most important thing to improve?",
    "If you have the option, would you like to work with this PM again? Why?",
]
PM_INSTRUCTIONS = ("Score each statement: 1 Poor, 2 Below expectations, 3 Meets expectations, "
                   "4 Above expectations, 5 Excellent. Choose N/O if you have not observed it. "
                   "A short comment helps (e.g. score 4, “Clear agendas every week”).")


def seed(apps, schema_editor):
    Form = apps.get_model("app", "EvaluationForm")
    Section = apps.get_model("app", "EvaluationSection")
    Question = apps.get_model("app", "EvaluationQuestion")

    pm, created = Form.objects.get_or_create(kind="pm_by_team", defaults={
        "title": "Project Manager Evaluation", "instructions": PM_INSTRUCTIONS, "is_ready": True})
    if created:
        for s_order, (title, weight, questions) in enumerate(PM_SECTIONS, start=1):
            section = Section.objects.create(form=pm, title=title, weight=Decimal(weight), order=s_order * 10)
            for q_order, text in enumerate(questions, start=1):
                Question.objects.create(form=pm, section=section, kind="rating", text=text, order=q_order * 10)
        for q_order, text in enumerate(PM_OPEN, start=1):
            Question.objects.create(form=pm, kind="text", text=text, order=q_order * 10)

    Form.objects.get_or_create(kind="pm_to_resource", defaults={
        "title": "Resource Evaluation (by the Project Manager)",
        "instructions": "", "is_ready": False})


class Migration(migrations.Migration):

    dependencies = [
        ("app", "0040_evaluations"),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
