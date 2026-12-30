"""
Subscription expiry reminders (in-app + push), sent ONLY on these days:
    3, 2, 1 days before expiry, on the expiry day, and 1, 2, 3 and 20 days after expiry.
Paid members only. Stops after renewal (old reminder is hidden, membership_enddate moves forward).

Run once a day from cron, e.g. 9 AM:
    python manage.py send_subscription_expiry_notifications

Test options:
    --dry-run              only print who would be notified
    --profile-id VM56645   run for one profile only
"""
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts.campaign_utils import EXPO_BATCH_SIZE, normalize_token, send_expo_batch
from accounts.membership_utils import (EXPIRY_NOTIFICATION_TYPE, NON_MEMBERSHIP_PLAN_IDS,
                                       expiry_days_left)
from authentication.models import Profile_notification, Registration1

# days_left (negative = after expiry) -> message. Days not listed here get no notification.
EXPIRY_SCHEDULE = {
    3: "Your Vysyamala membership expires in 3 days. Renew now to continue enjoying premium benefits.",
    2: "Only 2 days left! Renew your membership to stay connected with suitable matches.",
    1: "Your membership expires tomorrow. Renew now to enjoy uninterrupted services.",
    0: "Your membership expires today. Renew now to continue enjoying premium benefits.",
    -1: "Your membership has expired. Renew today to regain access to premium features.",
    -2: "Don't miss potential matches! Renew your Vysyamala membership today.",
    -3: "Continue your journey towards finding your life partner. Renew your membership now.",
    -20: "It's time to reconnect! Renew your Vysyamala membership and discover suitable matches.",
}
EXPIRY_TITLE_BEFORE = "Membership expiring soon"
EXPIRY_TITLE_AFTER = "Membership expired"
CTA_TEXT = "Renew My Membership"
CTA_REDIRECT = "membership_renewal"   # the app opens the renewal page for this value


class Command(BaseCommand):
    help = "Send daily in-app + push reminders before and after subscription expiry, until renewed"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Do not write or send anything")
        parser.add_argument("--profile-id", help="Only this profile")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        now = timezone.now()
        today_start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)

        qs = (Registration1.objects
              .filter(Status=1, membership_enddate__isnull=False,
                      membership_enddate__lte=now + timedelta(days=4))
              .exclude(Plan_id__in=NON_MEMBERSHIP_PLAN_IDS)
              .exclude(Plan_id__isnull=True))
        if options.get("profile_id"):
            qs = qs.filter(ProfileId=options["profile_id"])

        in_window, pushes, created, skipped = [], [], 0, 0
        unrenewed = set()   # every paid profile that is expiring/expired and not yet renewed
        for user in qs:
            unrenewed.add(user.ProfileId)
            days_left = expiry_days_left(user.membership_enddate, now)
            message = EXPIRY_SCHEDULE.get(days_left)
            if message is None:
                continue          # not one of the scheduled days -> no notification
            in_window.append(user.ProfileId)
            title = EXPIRY_TITLE_BEFORE if days_left >= 0 else EXPIRY_TITLE_AFTER

            already_sent_today = Profile_notification.objects.filter(
                profile_id=user.ProfileId, notification_type=EXPIRY_NOTIFICATION_TYPE,
                created_at__gte=today_start).exists()
            if already_sent_today:
                skipped += 1
                continue

            self.stdout.write(f"{user.ProfileId}: {message}")
            if dry_run:
                continue

            # in-app: keep only the latest reminder in the bell
            Profile_notification.objects.filter(
                profile_id=user.ProfileId, notification_type=EXPIRY_NOTIFICATION_TYPE, is_clear=0
            ).update(is_clear=1)
            Profile_notification.objects.create(
                profile_id=user.ProfileId, from_profile_id=user.ProfileId,
                notification_type=EXPIRY_NOTIFICATION_TYPE, message_titile=title, to_message=message,
                is_read=0, created_at=now)
            created += 1

            token = normalize_token(user.fcm_token)
            if token:
                pushes.append({"to": token, "title": title, "body": message, "sound": "default",
                               "data": {"type": EXPIRY_NOTIFICATION_TYPE, "days_left": days_left,
                                        "cta": CTA_TEXT, "redirect": CTA_REDIRECT}})

        # renewed profiles (their end date moved forward, so they are no longer expiring/expired):
        # hide their old reminders. Profiles still unrenewed keep their latest reminder in the bell.
        cleared = 0
        if not dry_run and not options.get("profile_id"):
            cleared = (Profile_notification.objects
                       .filter(notification_type=EXPIRY_NOTIFICATION_TYPE, is_clear=0)
                       .exclude(profile_id__in=unrenewed)
                       .update(is_clear=1))

        # push (even when the user is not in the app)
        sent = failed = 0
        if not dry_run:
            for start in range(0, len(pushes), EXPO_BATCH_SIZE):
                for status, error, _ticket in send_expo_batch(pushes[start:start + EXPO_BATCH_SIZE]):
                    if status == "sent":
                        sent += 1
                    else:
                        failed += 1
                        self.stdout.write(f"Push failed: {error}")

        self.stdout.write(
            f"{'DRY RUN - ' if dry_run else ''}in window: {len(in_window)}, in-app created: {created}, "
            f"already sent today: {skipped}, push sent: {sent}, push failed: {failed}, "
            f"old reminders cleared (renewed): {cleared}")