"""Automatic membership update after a CONFIRMED successful payment."""
import logging

from django.db import transaction as db_transaction
from django.utils import timezone

logger = logging.getLogger(__name__)


def add_one_year(dt):
    """Exactly one year later (29 Feb -> 28 Feb)."""
    try:
        return dt.replace(year=dt.year + 1)
    except ValueError:
        return dt.replace(year=dt.year + 1, day=28)


def apply_membership_after_payment(txn):
    """
    Call when a PaymentTransaction has just become successful (status 2).
    Sets plan, start date (= now) and end date (= exactly 1 year later) on the profile.
    - only status 2 transactions that contain a plan (upgrade or renewal) are applied
    - add-on only payments change nothing
    - safe to call twice for the same payment (it is skipped when already applied)
    Returns True when the membership was updated.
    """
    from accounts.models import (LoginDetails, PlanFeatureLimit, PlanSubscription,
                                 Profile_PlanFeatureLimit)

    if str(txn.status) != "2":
        return False
    plan_id = str(txn.plan_id or "").strip()
    if not plan_id.isdigit() or int(plan_id) == 0:
        return False

    # already applied for this payment? (subscription of this payment already has validity dates)
    sub = PlanSubscription.objects.filter(trans_id=txn.id).first()
    if not sub and txn.order_id:
        sub = PlanSubscription.objects.filter(order_id=txn.order_id).order_by('-id').first()
    if sub and sub.validity_startdate:
        return False

    login = LoginDetails.objects.filter(ProfileId=txn.profile_id).first()
    if not login:
        return False
    if str(login.status) != "1":
        logger.info("Membership not updated for %s: profile status is %s", txn.profile_id, login.status)
        return False

    start = timezone.now()
    end = add_one_year(start)

    with db_transaction.atomic():
        login.Plan_id = plan_id
        login.plan_status = int(plan_id)
        login.secondary_status = 5
        login.membership_startdate = start
        login.membership_enddate = end
        login.save(update_fields=["Plan_id", "plan_status", "secondary_status",
                                  "membership_startdate", "membership_enddate"])
        if sub:
            sub.validity_startdate = start
            sub.validity_enddate = end
            sub.save(update_fields=["validity_startdate", "validity_enddate"])

    # plan limits / features of the new plan (same copy that Save_plan_package does)
    try:
        with db_transaction.atomic():
            feats = PlanFeatureLimit.objects.filter(plan_id=plan_id).values().first()
            if feats:
                feats.pop("id", None)
                feats.pop("plan_id", None)
                feats.update({"plan_id": plan_id, "membership_fromdate": start,
                              "membership_todate": end, "status": 1})
                Profile_PlanFeatureLimit.objects.filter(profile_id=txn.profile_id).update(**feats)
    except Exception:
        logger.exception("Plan feature limits not updated for %s", txn.profile_id)

    return True