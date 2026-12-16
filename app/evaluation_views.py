"""
Evaluations (web): admin pages to edit the questions, generate the survey
links and read the results / PDF report, plus the anonymous survey page.
"""
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.staticfiles import finders
from django.core.exceptions import PermissionDenied
from django.db.models import Max, Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_POST

from .evaluation_utils import (
    SCORE_LABELS, audience, campaign_results, campaign_summary, can_manage_evaluations, create_campaign,
    default_teams, default_testers, delivery_summary, invite_missing, missing_people, parse_submission,
    rating_items, remind_pending, retry_failed, send_pending_emails, submit_response,
)
from .models import (CustomUser, EvaluationCampaign, EvaluationForm, EvaluationInvite, EvaluationQuestion,
                     EvaluationSection, Team)


def _require_admin(user):
    if not can_manage_evaluations(user):
        raise PermissionDenied


def _visible_campaign(user, pk):
    """Admins see every campaign except the ones about themselves."""
    _require_admin(user)
    campaign = get_object_or_404(EvaluationCampaign.objects.select_related("form", "subject", "created_by"), pk=pk)
    if campaign.subject_id == user.pk:
        raise PermissionDenied
    return campaign


# ---------------------------------------------------------------------------
# Home: forms, generate links, past rounds
# ---------------------------------------------------------------------------
@login_required
def evaluations_home(request):
    _require_admin(request.user)
    forms = list(EvaluationForm.objects.all().order_by("pk"))
    for f in forms:
        f.rating_count = f.questions.filter(kind="rating", is_active=True).count()
        f.open_count = f.questions.filter(kind="text", is_active=True).count()
        f.weight_total = f.sections.aggregate(t=Sum("weight"))["t"] or Decimal("0")
    campaigns = (EvaluationCampaign.objects.exclude(subject=request.user)
                 .select_related("form", "subject"))
    rows = [(c, campaign_summary(c)) for c in campaigns]
    pms = CustomUser.objects.filter(is_active=True, team__title="PMO").exclude(pk=request.user.pk)
    others = CustomUser.objects.filter(is_active=True).exclude(team__title="PMO").exclude(pk=request.user.pk)
    month = timezone.localdate().month
    return render(request, "evaluations/home.html", {
        "forms": forms,
        "rows": rows,
        "pms": pms.order_by("full_name"),
        "others": others.order_by("full_name"),
        "teams": Team.objects.all().order_by("title"),
        "default_team_ids": set(default_teams().values_list("pk", flat=True)),
        "default_period": f"Q{(month - 1) // 3 + 1} {timezone.localdate().year}",
        "testers": _tester_choices(),
        "default_tester_ids": set(default_testers().values_list("pk", flat=True)),
    })


def _tester_choices():
    """Active users with an e-mail, the default testers first."""
    defaults = set(default_testers().values_list("pk", flat=True))
    users = CustomUser.objects.filter(is_active=True).exclude(email="").order_by("full_name", "username")
    return sorted(users, key=lambda u: u.pk not in defaults)


@login_required
@require_POST
def evaluation_generate(request):
    _require_admin(request.user)
    form = get_object_or_404(EvaluationForm, pk=request.POST.get("form"))
    subject = CustomUser.objects.filter(pk=request.POST.get("subject"), is_active=True).first()
    period = (request.POST.get("period") or "").strip()
    teams = list(Team.objects.filter(pk__in=request.POST.getlist("teams")))
    closes_on = parse_date(request.POST.get("closes_on") or "")
    is_test = request.POST.get("test_run") == "1"
    testers = list(CustomUser.objects.filter(pk__in=request.POST.getlist("testers"), is_active=True)) if is_test else None
    if subject is None:
        messages.error(request, "Choose the person to evaluate.")
    elif subject.pk == request.user.pk:
        messages.error(request, "You cannot generate an evaluation about yourself.")
    elif not period:
        messages.error(request, "Write the evaluation period (e.g. Q4 2026).")
    elif is_test and not testers:
        messages.error(request, "Choose at least one tester for the test run.")
    elif not is_test and not teams:
        messages.error(request, "Choose at least one team to send the evaluation to.")
    else:
        try:
            campaign, n = create_campaign(form, subject, period, teams, request.user, closes_on,
                                                    testers=testers)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("evaluations_home")
        if campaign.is_test:
            msg = (f"TEST evaluation of {subject.full_name} sent only to {n} tester{'s' if n != 1 else ''}: "
                   + ", ".join(i.user.full_name or i.user.username for i in campaign.invites.select_related("user"))
                   + ". The teams received nothing.")
        else:
            msg = f"Evaluation of {subject.full_name} ({campaign.period}) sent to {n} people."
        messages.success(request, msg + " The e-mails are being sent now — keep this page open until it says done.")
        return redirect("evaluation_campaign", pk=campaign.pk)
    return redirect("evaluations_home")


@login_required
def evaluation_audience_preview(request):
    """Who would receive it (names only) — shown before sending."""
    _require_admin(request.user)
    subject = CustomUser.objects.filter(pk=request.GET.get("subject")).first()
    teams = Team.objects.filter(pk__in=request.GET.getlist("teams"))
    if subject is None:
        return render(request, "evaluations/_audience.html", {"people": [], "no_subject": True})
    return render(request, "evaluations/_audience.html", {"people": audience(teams, subject)})


# ---------------------------------------------------------------------------
# One round: results, close/reopen, reminders, PDF
# ---------------------------------------------------------------------------
@login_required
def evaluation_campaign(request, pk):
    campaign = _visible_campaign(request.user, pk)
    results = campaign_results(campaign)
    pending = campaign.invites.filter(submitted=False).count()
    return render(request, "evaluations/campaign.html", {
        "campaign": campaign, "r": results, "pending": pending, "score_labels": SCORE_LABELS,
        "delivery": delivery_summary(campaign),
        # Names and delivery only — never whether someone answered (answers stay anonymous).
        "invites": campaign.invites.select_related("user").order_by("email_status", "user__full_name"),
        "missing": missing_people(campaign) if campaign.is_open else [],
    })


@login_required
@require_POST
def evaluation_send_batch(request, pk):
    """Send the next few waiting e-mails of a round (called repeatedly by the round page)."""
    campaign = _visible_campaign(request.user, pk)
    return JsonResponse(send_pending_emails(campaign))


@login_required
@require_POST
def evaluation_campaign_action(request, pk):
    campaign = _visible_campaign(request.user, pk)
    action = request.POST.get("action")
    if action == "close":
        campaign.is_open = False
        campaign.save(update_fields=["is_open"])
        messages.info(request, "Evaluation closed — the links no longer accept answers.")
    elif action == "reopen":
        campaign.is_open = True
        campaign.save(update_fields=["is_open"])
        messages.success(request, "Evaluation reopened.")
    elif action == "remind":
        if not campaign.is_open:
            messages.warning(request, "Reopen the evaluation before sending reminders.")
        else:
            n = remind_pending(campaign)
            if n == 0:
                messages.info(request, "Everybody has already answered.")
            else:
                messages.success(request, f"Reminder queued for the {n} people who have not answered yet — "
                                          "the e-mails are being sent now.")
    elif action in ("retry_failed", "retry_unknown"):
        n = retry_failed(campaign, include_unknown=action == "retry_unknown")
        messages.info(request, f"Sending again to {n} {'person' if n == 1 else 'people'}…" if n
                      else "Nothing to send again.")
    elif action == "invite_missing":
        if not campaign.is_open:
            messages.warning(request, "Reopen the evaluation before inviting more people.")
        else:
            n = invite_missing(campaign)
            messages.success(request, f"Links created for {n} more {'person' if n == 1 else 'people'} — "
                                      "the e-mails are being sent now." if n else "Everybody already has a link.")
    elif action == "delete":
        if campaign.responses.exists() and not campaign.is_test:
            messages.error(request, "This evaluation already has answers, so it can only be closed, not deleted.")
        else:
            campaign.delete()
            messages.success(request, "Evaluation deleted.")
            return redirect("evaluations_home")
    return redirect("evaluation_campaign", pk=campaign.pk)


def _logo_uri():
    path = finders.find("img/Smart-System-Logo.webp")
    return f"file:///{path.replace(chr(92), '/').lstrip('/')}" if path else ""


@login_required
def evaluation_report_pdf(request, pk):
    campaign = _visible_campaign(request.user, pk)
    results = campaign_results(campaign)
    html = render_to_string("evaluations/report_pdf.html", {
        "campaign": campaign, "r": results, "logo": _logo_uri(), "generated_at": timezone.localtime(),
        "generated_by": request.user, "score_labels": SCORE_LABELS,
    })
    from weasyprint import HTML
    pdf = HTML(string=html, base_url=request.build_absolute_uri("/")).write_pdf()
    name = (campaign.subject.full_name or campaign.subject.username).replace(" ", "_")
    period = campaign.period.replace(" ", "_")
    response = HttpResponse(pdf, content_type="application/pdf")
    disposition = "inline" if request.GET.get("inline") else "attachment"
    response["Content-Disposition"] = f'{disposition}; filename="Evaluation_{name}_{period}.pdf"'
    return response


# ---------------------------------------------------------------------------
# Editing the questions
# ---------------------------------------------------------------------------
def _dec(value, default):
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return default
    return max(Decimal("0"), min(Decimal("100"), d))


def _int(value, default):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


@login_required
def evaluation_form_edit(request, pk):
    _require_admin(request.user)
    form = get_object_or_404(EvaluationForm, pk=pk)
    if request.method == "POST":
        action = request.POST.get("action", "")
        p = request.POST
        if action == "form":
            form.title = (p.get("title") or form.title).strip()[:200]
            form.instructions = (p.get("instructions") or "").strip()
            form.is_ready = p.get("is_ready") == "on"
            form.save()
            messages.success(request, "Form details saved.")
        elif action == "add_section":
            title = (p.get("title") or "").strip()
            if title:
                last = form.sections.aggregate(m=Max("order"))["m"] or 0
                EvaluationSection.objects.create(form=form, title=title[:200], order=last + 10,
                                                 weight=_dec(p.get("weight"), Decimal("0")))
                messages.success(request, f"Area “{title}” added.")
            else:
                messages.error(request, "Write the area title.")
        elif action in ("save_section", "delete_section"):
            section = get_object_or_404(EvaluationSection, pk=p.get("id"), form=form)
            if action == "delete_section":
                section.delete()
                messages.success(request, f"Area “{section.title}” and its questions deleted.")
            else:
                section.title = (p.get("title") or section.title).strip()[:200]
                section.weight = _dec(p.get("weight"), section.weight)
                section.order = _int(p.get("order"), section.order)
                section.save()
                messages.success(request, f"Area “{section.title}” saved.")
        elif action == "add_question":
            text = (p.get("text") or "").strip()
            kind = "text" if p.get("kind") == "text" else "rating"
            section = None
            if kind == "rating":
                section = form.sections.filter(pk=p.get("section")).first()
            if not text:
                messages.error(request, "Write the question.")
            elif kind == "rating" and section is None:
                messages.error(request, "Choose the area the rating question belongs to.")
            else:
                scope = section.questions if section else form.questions.filter(kind="text")
                last = scope.aggregate(m=Max("order"))["m"] or 0
                EvaluationQuestion.objects.create(form=form, section=section, kind=kind, text=text,
                                                  order=last + 10)
                messages.success(request, "Question added.")
        elif action in ("save_question", "delete_question"):
            q = get_object_or_404(EvaluationQuestion, pk=p.get("id"), form=form)
            if action == "delete_question":
                q.delete()
                messages.success(request, "Question deleted.")
            else:
                q.text = (p.get("text") or q.text).strip()
                q.order = _int(p.get("order"), q.order)
                q.is_active = p.get("is_active") == "on"
                if q.kind == "rating" and p.get("section"):
                    q.section = form.sections.filter(pk=p.get("section")).first() or q.section
                q.save()
                messages.success(request, "Question saved.")
        return redirect("evaluation_form_edit", pk=form.pk)

    sections = list(form.sections.prefetch_related("questions"))
    weight_total = sum((s.weight for s in sections), Decimal("0"))
    return render(request, "evaluations/form_edit.html", {
        "form": form, "sections": sections, "weight_total": weight_total,
        "open_questions": form.questions.filter(kind="text"),
    })


# ---------------------------------------------------------------------------
# The anonymous survey (personal link, no login needed)
# ---------------------------------------------------------------------------
def evaluation_survey(request, token):
    invite = (EvaluationInvite.objects.select_related("campaign", "campaign__subject", "campaign__form")
              .filter(token=token).first())
    if invite is None:
        raise Http404("This evaluation link is not valid.")
    campaign = invite.campaign
    today = timezone.localdate()
    closed = (not campaign.is_open) or (campaign.closes_on and campaign.closes_on < today)
    ctx = {"campaign": campaign, "snap": campaign.snapshot, "subject_name": campaign.subject.full_name}

    if invite.submitted:
        return render(request, "evaluations/survey_done.html", dict(ctx, already=True))
    if closed:
        return render(request, "evaluations/survey_done.html", dict(ctx, closed=True))

    values, missing = {}, []
    if request.method == "POST":
        answers, open_answers, missing = parse_submission(campaign.snapshot, request.POST)
        if not missing:
            submit_response(invite, answers, open_answers)
            return render(request, "evaluations/survey_done.html", dict(ctx, thanks=True))
        values = request.POST

    sections = []
    for s in campaign.snapshot.get("sections", []):
        sections.append({"title": s["title"], "questions": [
            {"id": q["id"], "text": q["text"], "value": values.get(f"q{q['id']}", ""),
             "comment": values.get(f"c{q['id']}", ""), "missing": str(q["id"]) in missing}
            for q in s["questions"]]})
    open_qs = [{"id": q["id"], "text": q["text"], "value": values.get(f"o{q['id']}", "")}
               for q in campaign.snapshot.get("open_questions", [])]
    return render(request, "evaluations/survey.html", dict(
        ctx, sections=sections, open_qs=open_qs, missing_count=len(missing),
        total=len(rating_items(campaign.snapshot)), scores=[(k, v) for k, v in SCORE_LABELS.items()]))
