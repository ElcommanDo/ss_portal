from django.utils import timezone
from datetime import timedelta


def task_alerts(request):
    """
    Exposes task notification counters to every template (used for the
    Tasks nav/dashboard badge): how many brand-new tasks are waiting to be
    acknowledged, and how many in-progress tasks are close to (or past)
    their deadline.
    """
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {}

    from .models import Assignement, Notification

    my_tasks = Assignement.objects.filter(employee=user)

    new_tasks_count = my_tasks.filter(status__in=['Assigned', 'Reopened']).count()

    soon_cutoff = timezone.now() + timedelta(days=2)
    tasks_due_soon_count = my_tasks.filter(
        status__in=['InProgress', 'Reopened'],
        deadline__lte=soon_cutoff,
    ).count()

    return {
        "new_tasks_count": new_tasks_count,
        "tasks_due_soon_count": tasks_due_soon_count,
        "tasks_alert_count": new_tasks_count + tasks_due_soon_count,
        "unread_notifications_count": Notification.objects.filter(recipient=user, is_read=False).count(),
        "recent_notifications": Notification.objects.filter(recipient=user)[:10],
    }
