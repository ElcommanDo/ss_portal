"""Template helpers for the Tasks list: query-string links and sortable column headers."""
from django import template
from django.utils.html import format_html

register = template.Library()


@register.simple_tag(takes_context=True)
def qs(context, **changes):
    """'?…' with the current query string, the given keys replaced (None/'' removes a key)."""
    params = context["request"].GET.copy()
    for key, value in changes.items():
        if value in (None, ""):
            params.pop(key, None)
        else:
            params[key] = value
    encoded = params.urlencode()
    return f"?{encoded}" if encoded else "?"


@register.simple_tag(takes_context=True)
def sort_th(context, section, column, label, current, extra_class=""):
    """
    A clickable <th>: the first click sorts ascending, the next descending
    (like Maximo's List view). `current` is the section's active sort ("start", "-title"…).
    Changing the sort goes back to page 1 of that section.
    """
    active = current.lstrip("-") == column
    desc = current.startswith("-")
    new = f"-{column}" if active and not desc else column
    params = context["request"].GET.copy()
    params[f"s_{section}"] = new
    params.pop(f"p_{section}", None)
    if active:
        icon = "fa-sort-down" if desc else "fa-sort-up"
        aria = "descending" if desc else "ascending"
    else:
        icon, aria = "fa-sort", "none"
    return format_html(
        '<th class="sortable {}{}" aria-sort="{}"><a href="?{}#sec-{}" title="Sort by {}">{} <i class="fas {} sort-icon"></i></a></th>',
        extra_class, " sorted" if active else "", aria, params.urlencode(), section, label, label, icon)


@register.filter
def spaced(value):
    """Maximo_Technical -> Maximo Technical."""
    return str(value or "").replace("_", " ")
