"""Template context processors for global navigation counts."""
from __future__ import annotations


def outreach_nav_counts(request):
    """Expose Interested & Positive lead count globally for the top navbar badge."""
    try:
        from outreach.services.inbound_tracker import get_interested_positive_targets_qs

        count = get_interested_positive_targets_qs().count()
    except Exception:
        count = 0
    return {"warm_leads_count": count}
