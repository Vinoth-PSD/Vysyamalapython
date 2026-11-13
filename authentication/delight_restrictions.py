"""
Delight membership profiles (Plan_id 16).

Normal members must not see Delight profiles. When a normal member searches
for / opens a Delight profile, show the "Profile Under Delight Membership"
message instead of "Profile Not Found".

Exception (existing rule): a Delight member can see another Delight member
only if that profile has allow_visit = 1.
"""
from django.http import JsonResponse

DELIGHT_PLAN_ID = 16
DELIGHT_SUPPORT_PHONE = "9944851550"
DELIGHT_TITLE = "Profile Under Delight Membership"
DELIGHT_MESSAGE = (
    "This profile is currently under Vysyamala Delight Membership. "
    "For further details, please contact our administration team."
)


def _norm(value):
    return str(value or "").strip().upper()


def _plan_info(profile_id):
    """Return (plan_id, allow_visit) for a ProfileId, or None if not found."""
    from . import models  # imported here to avoid circular import
    row = (
        models.Registration1.objects
        .filter(ProfileId=_norm(profile_id))
        .values("Plan_id", "allow_visit")
        .first()
    )
    if not row:
        return None
    try:
        plan = int(row["Plan_id"])
    except (TypeError, ValueError):
        plan = None
    return plan, row["allow_visit"]


def is_delight_profile(profile_id):
    """True if this ProfileId is on the Delight plan."""
    info = _plan_info(profile_id)
    return bool(info and info[0] == DELIGHT_PLAN_ID)


def is_delight_restricted(target_profile_id, viewer_profile_id=None):
    """
    True if `target_profile_id` is a Delight profile that the viewer
    is NOT allowed to see.
    """
    if not target_profile_id:
        return False
    target = _plan_info(target_profile_id)
    if not target or target[0] != DELIGHT_PLAN_ID:
        return False  # not a Delight profile -> normal behaviour

    if _norm(target_profile_id) == _norm(viewer_profile_id):
        return False  # own profile (search view handles this itself)

    # Delight viewer may see a Delight profile only when allow_visit = 1
    viewer = _plan_info(viewer_profile_id) if viewer_profile_id else None
    if viewer and viewer[0] == DELIGHT_PLAN_ID and str(target[1]) == "1":
        return False
    return True


def delight_restricted_response():
    """Message shown instead of 'Profile Not Found'."""
    return JsonResponse(
        {
            "status": "restricted",
            "Status": 0,
            "restricted_type": "delight_membership",
            "title": DELIGHT_TITLE,
            "message": DELIGHT_MESSAGE,
            "contact_number": DELIGHT_SUPPORT_PHONE,
            "contact_label": "Vysyamala Customer Support",
        },
        status=200,
    )