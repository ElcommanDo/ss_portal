"""
Evaluations: who is invited, the anonymous survey links, and the scoring.

Scoring follows the PM_Evaluation Excel sheet: each section has a weight
(% of the final score) split evenly between its rating questions; a score of
1–5 counts as score/5 of the item. Questions answered "N/O" (not observed)
are left out and the remaining weights are rescaled, so they never pull the
score down.
"""
import secrets
import time
from collections import defaultdict
from decimal import Decimal

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.db import transaction
from django.db.models import Count, Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from .models import (CustomUser, EvaluationCampaign, EvaluationInvite, EvaluationResponse, Notification,
                     Team)
from .task_utils import absolute_url, team_leader_of

# Teams whose members and leaders evaluate the project managers (pre-ticked when generating links).
DEFAULT_AUDIENCE_TEAMS = ("Infra_Team", "Maximo_Technical", "Maximo_Functional", "SDM")
# Never invited, whatever their team.
EXCLUDED_ROLES = ("ceo",)

MIN_GROUP_SIZE = 3

SCORE_LABELS = {1: "Poor", 2: "Below expectations", 3: "Meets expectations", 4: "Above expectations",
                5: "Excellent"}


def can_manage_evaluations(user):
    return bool(user and user.is_authenticated and (user.is_superuser or user.role == "admin"))


def rating_label(percent):
    """Word for a final percentage (100% = all 5s, 60% = all 3s)."""
    if percent is None:
        return "No answers yet"
    p = float(percent)
    if p >= 90:
        return "Excellent"
    if p >= 70:
        return "Above expectations"
    if p >= 50:
        return "Meets expectations"
    if p >= 30:
        return "Below expectations"
    return "Poor"


# ---------------------------------------------------------------------------
# Form -> snapshot
# ---------------------------------------------------------------------------
def build_snapshot(form):
    """Freeze the form's current active questions (what the evaluators will see)."""
    sections = []
    for s in form.sections.all():
        qs = [{"id": q.pk, "text": q.text} for q in s.questions.filter(is_active=True, kind="rating")]
        if qs:
            sections.append({"id": s.pk, "title": s.title, "weight": float(s.weight), "questions": qs})
    open_qs = [{"id": q.pk, "text": q.text}
               for q in form.questions.filter(is_active=True, kind="text")]
    return {"title": form.title, "instructions": form.instructions, "sections": sections,
            "open_questions": open_qs}


def rating_items(snapshot):
    """[(question_id_str, section_index, item_weight, text)] for every rating question."""
    items = []
    for si, s in enumerate(snapshot.get("sections", [])):
        n = len(s["questions"]) or 1
        for q in s["questions"]:
            items.append((str(q["id"]), si, s["weight"] / n, q["text"]))
    return items


def score_answers(snapshot, answers):
    """Final % for one set of answers ({qid: {"score": 1-5|None}}), or None if nothing was scored."""
    total_w = got = 0.0
    for qid, _si, w, _t in rating_items(snapshot):
        score = (answers.get(qid) or {}).get("score")
        if score:
            total_w += w
            got += w * score / 5
    if not total_w:
        return None
    return Decimal(str(round(got / total_w * 100, 2)))


# ---------------------------------------------------------------------------
# Who is invited
# ---------------------------------------------------------------------------
def audience(teams, subject):
    """
    Active members of `teams` plus each team's leader — never the evaluated
    person, never the CEO. Returns [(user, is_leader)] sorted by name.
    """
    people = {}
    leaders = set()
    for team in teams:
        lead = team_leader_of(team)
        if lead is not None:
            leaders.add(lead.pk)
            people[lead.pk] = lead
    members = CustomUser.objects.filter(is_active=True, team__in=teams)
    for u in members:
        people[u.pk] = u
    out = []
    for pk, u in people.items():
        if u.pk == subject.pk or u.role in EXCLUDED_ROLES or not u.is_active:
            continue
        out.append((u, pk in leaders or u.role == "leader"))
    out.sort(key=lambda p: (p[0].full_name or p[0].username).lower())
    return out


def default_teams():
    return Team.objects.filter(title__in=DEFAULT_AUDIENCE_TEAMS)


# ---------------------------------------------------------------------------
# Links, notifications, e-mails
# ---------------------------------------------------------------------------
def survey_path(invite):
    return reverse("evaluation_survey", args=[invite.token])


def _invite_title(invite, reminder):
    campaign = invite.campaign
    who = campaign.subject.full_name or campaign.subject.username
    title = (f"Reminder: evaluate {who} ({campaign.period})" if reminder
             else f"Your anonymous evaluation of {who} ({campaign.period})")
    return ("[TEST] " if campaign.is_test else "") + title


INVITE_MSG = "Your answers are anonymous — nobody can see who answered what. It takes about 5 minutes."


def _notify_invite(invite, reminder=False):
    """In-app notification with the personal link (instant — no e-mail)."""
    Notification.objects.create(recipient=invite.user, title=_invite_title(invite, reminder)[:200],
                                message=INVITE_MSG, url=survey_path(invite))


def _invite_email(invite):
    """The e-mail with the personal link, ready to send."""
    campaign = invite.campaign
    reminder = invite.email_kind == "reminder"
    title = _invite_title(invite, reminder)
    url = absolute_url(survey_path(invite))
    html = render_to_string("evaluation_invite_email.html", {
        "recipient": invite.user, "campaign": campaign,
        "subject_name": campaign.subject.full_name or campaign.subject.username, "reminder": reminder,
        "survey_url": url,
        "question_count": sum(len(s["questions"]) for s in campaign.snapshot.get("sections", []))
                          + len(campaign.snapshot.get("open_questions", [])),
    })
    msg = EmailMultiAlternatives(subject=("⏰ " if reminder else "📝 ") + title, body=f"{INVITE_MSG}\n{url}",
                                 from_email=settings.DEFAULT_FROM_EMAIL, to=[invite.user.email])
    msg.attach_alternative(html, "text/html")
    return msg


def _queue_invite(invite, reminder=False):
    """Mark the e-mail as waiting to be sent (or as impossible without an address)."""
    invite.email_kind = "reminder" if reminder else "invite"
    invite.email_status = "pending" if invite.user.email else "no_email"
    invite.email_error = ""


# E-mails are sent a few at a time over one SMTP connection, so no single
# request runs into the server's time limit (the cause of half-sent rounds).
SEND_BATCH_SIZE = 6
SEND_TIME_BUDGET = 12  # seconds per batch


def send_pending_emails(campaign, limit=SEND_BATCH_SIZE, budget=SEND_TIME_BUDGET):
    """Send up to `limit` waiting e-mails of a round and record each result. Returns delivery_summary()."""
    started = time.monotonic()
    batch = list(campaign.invites.filter(email_status="pending")
                 .select_related("user", "campaign", "campaign__subject").order_by("pk")[:limit])
    if batch:
        conn = get_connection(fail_silently=False)
        try:
            conn.open()
        except Exception as exc:  # cannot reach / log in to the mail server: nothing in this batch went out
            for inv in batch:
                inv.email_status, inv.email_error = "failed", f"Mail server: {exc}"[:300]
                inv.save(update_fields=["email_status", "email_error"])
            return delivery_summary(campaign)
        try:
            for inv in batch:
                if time.monotonic() - started > budget:
                    break
                try:
                    conn.send_messages([_invite_email(inv)])
                    inv.email_status, inv.email_error, inv.email_sent_at = "sent", "", timezone.now()
                except Exception as exc:
                    inv.email_status, inv.email_error = "failed", str(exc)[:300] or exc.__class__.__name__
                inv.save(update_fields=["email_status", "email_error", "email_sent_at"])
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return delivery_summary(campaign)


def delivery_summary(campaign):
    counts = dict(campaign.invites.values_list("email_status").annotate(n=Count("pk")))
    out = {k: counts.get(k, 0) for k, _ in EvaluationInvite.EMAIL_STATUS}
    out["total"] = sum(out.values())
    out["done"] = out["pending"] == 0
    return out


def retry_failed(campaign, include_unknown=False):
    """Put failed (and optionally unknown) e-mails back in the queue. Returns how many."""
    statuses = ["failed"] + (["unknown"] if include_unknown else [])
    return campaign.invites.filter(email_status__in=statuses).update(email_status="pending", email_error="")


# Pre-ticked testers for a test round (usernames, case-insensitive).
DEFAULT_TESTERS = ("amustafa", "semad")


def default_testers():
    q = Q()
    for name in DEFAULT_TESTERS:
        q |= Q(username__iexact=name)
    return CustomUser.objects.filter(q, is_active=True)


def tester_audience(users, subject):
    """A test round goes only to the chosen testers (never the evaluated person)."""
    out = []
    for u in users:
        if u.pk == subject.pk or not u.is_active:
            continue
        leader = team_leader_of(u.team) if u.team_id else None
        out.append((u, bool(leader and leader.pk == u.pk)))
    return out


def create_campaign(form, subject, period, teams, actor, closes_on=None, testers=None):
    """
    Freeze the questions, create one personal link per evaluator and send them
    (in-app notification now, e-mail queued). Returns (campaign, invited_count).
    With `testers` it is a test round: only those users get the link.
    Raises ValueError when there is nothing to send or nobody to send it to.
    """
    if not form.is_ready:
        raise ValueError("This evaluation form is not ready yet.")
    snapshot = build_snapshot(form)
    if not snapshot["sections"] and not snapshot["open_questions"]:
        raise ValueError("The form has no active questions.")
    is_test = testers is not None
    people = tester_audience(testers, subject) if is_test else audience(teams, subject)
    if not people:
        raise ValueError("Choose at least one tester (other than the evaluated person)." if is_test
                         else "Nobody in the chosen teams can receive this evaluation.")
    campaign = EvaluationCampaign.objects.create(form=form, subject=subject, period=period.strip(),
                                                 snapshot=snapshot, closes_on=closes_on, created_by=actor,
                                                 is_test=is_test)
    if not is_test:
        campaign.teams.set(teams)
    _create_invites(campaign, people)
    return campaign, len(people)


@transaction.atomic
def _create_invites(campaign, people):
    """Links + in-app notifications for everyone at once; the e-mails wait in the queue."""
    for user, is_leader in people:
        invite = EvaluationInvite(campaign=campaign, user=user, is_leader=is_leader,
                                  token=secrets.token_urlsafe(32))
        _queue_invite(invite)
        invite.save()
        _notify_invite(invite)


def missing_people(campaign):
    """People in the round's teams who have no link yet (e.g. a round cut off half-way, or new joiners)."""
    if campaign.is_test:
        return []
    have = set(campaign.invites.values_list("user_id", flat=True))
    return [(u, leader) for u, leader in audience(campaign.teams.all(), campaign.subject) if u.pk not in have]


def invite_missing(campaign):
    people = missing_people(campaign)
    _create_invites(campaign, people)
    return len(people)


@transaction.atomic
def remind_pending(campaign):
    """Queue a reminder for everyone who has not answered yet. Returns how many."""
    pending = list(campaign.invites.filter(submitted=False).select_related("user", "campaign", "campaign__subject"))
    for invite in pending:
        _queue_invite(invite, reminder=True)
        invite.reminded_at = timezone.now()
        invite.save(update_fields=["email_kind", "email_status", "email_error", "reminded_at"])
        _notify_invite(invite, reminder=True)
    return len(pending)


# ---------------------------------------------------------------------------
# Answering
# ---------------------------------------------------------------------------
def parse_submission(snapshot, data):
    """
    Read the survey form. Every rating question needs 1–5 or "na".
    Returns (answers, open_answers, errors).
    """
    answers, open_answers, errors = {}, {}, []
    for qid, _si, _w, text in rating_items(snapshot):
        raw = (data.get(f"q{qid}") or "").strip()
        comment = (data.get(f"c{qid}") or "").strip()[:1000]
        if raw == "na":
            score = None
        elif raw in ("1", "2", "3", "4", "5"):
            score = int(raw)
        else:
            errors.append(qid)
            continue
        answers[qid] = {"score": score, "comment": comment}
    for q in snapshot.get("open_questions", []):
        text = (data.get(f"o{q['id']}") or "").strip()[:3000]
        if text:
            open_answers[str(q["id"])] = text
    return answers, open_answers, errors


def submit_response(invite, answers, open_answers):
    """Save the anonymous response and mark the invite as used (the two are never linked)."""
    campaign = invite.campaign
    response = EvaluationResponse.objects.create(
        campaign=campaign, respondent_group="leader" if invite.is_leader else "member",
        answers=answers, open_answers=open_answers,
        score_percent=score_answers(campaign.snapshot, answers))
    invite.submitted = True
    invite.save(update_fields=["submitted"])
    return response


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------
def campaign_results(campaign):
    """Everything the results page and the PDF report show."""
    snap = campaign.snapshot
    responses = list(campaign.responses.all())
    invited = campaign.invites.count()
    answered = sum(1 for _ in responses)

    sections = []
    total_w = got = 0.0
    for si, s in enumerate(snap.get("sections", [])):
        n_q = len(s["questions"]) or 1
        item_w = s["weight"] / n_q
        rows = []
        sec_sum = sec_n = 0.0
        for q in s["questions"]:
            qid = str(q["id"])
            dist = {k: 0 for k in (1, 2, 3, 4, 5)}
            not_observed = 0
            comments = []
            for r in responses:
                a = r.answers.get(qid)
                if not a:
                    continue
                if a.get("score"):
                    dist[a["score"]] += 1
                else:
                    not_observed += 1
                if a.get("comment"):
                    comments.append(a["comment"])
            n = sum(dist.values())
            avg = (sum(k * v for k, v in dist.items()) / n) if n else None
            if avg is not None:
                total_w += item_w
                got += item_w * avg / 5
                sec_sum += avg
                sec_n += 1
            rows.append({
                "id": qid, "text": q["text"], "avg": round(avg, 2) if avg is not None else None,
                "percent": round(avg / 5 * 100, 1) if avg is not None else None,
                # Sorted, not in answer order, so comments can't be matched across questions.
                "count": n, "not_observed": not_observed, "comments": sorted(comments, key=str.lower),
                "dist": [(k, dist[k], round(dist[k] / n * 100) if n else 0) for k in (1, 2, 3, 4, 5)],
            })
        sec_avg = sec_sum / sec_n if sec_n else None
        sections.append({
            "title": s["title"], "weight": s["weight"], "questions": rows,
            "avg": round(sec_avg, 2) if sec_avg is not None else None,
            "percent": round(sec_avg / 5 * 100, 1) if sec_avg is not None else None,
        })

    final = round(got / total_w * 100, 1) if total_w else None
    open_qs = []
    for q in snap.get("open_questions", []):
        qid = str(q["id"])
        open_qs.append({"text": q["text"], "answers": sorted((r.open_answers[qid] for r in responses
                                                             if r.open_answers.get(qid)), key=str.lower)})
    groups = defaultdict(list)
    for r in responses:
        if r.score_percent is not None:
            groups[r.respondent_group].append(float(r.score_percent))
    # A group's score is only shown with 3+ answers, so a single leader's score can't be singled out.
    by_group = [{"label": label, "count": len(groups.get(key, [])),
                 "hidden": 0 < len(groups.get(key, [])) < MIN_GROUP_SIZE,
                 "percent": (round(sum(groups[key]) / len(groups[key]), 1)
                             if len(groups.get(key, [])) >= MIN_GROUP_SIZE else None)}
                for key, label in EvaluationResponse.GROUP_CHOICES]
    strengths = sorted((q for s in sections for q in s["questions"] if q["avg"] is not None),
                       key=lambda q: -q["avg"])
    return {
        "invited": invited, "answered": answered,
        "response_rate": round(answered / invited * 100) if invited else 0,
        "final": final, "final_label": rating_label(final),
        "sections": sections, "open_questions": open_qs, "by_group": by_group,
        "top": strengths[:3], "bottom": list(reversed(strengths[-3:])) if len(strengths) > 3 else [],
        "few_answers": 0 < answered < 3,
    }


def campaign_summary(campaign):
    """Small numbers for list pages."""
    invited = campaign.invites.count()
    answered = campaign.invites.filter(submitted=True).count()
    res = campaign_results(campaign) if answered else None
    return {"invited": invited, "answered": answered,
            "final": res["final"] if res else None,
            "label": res["final_label"] if res else "No answers yet"}
