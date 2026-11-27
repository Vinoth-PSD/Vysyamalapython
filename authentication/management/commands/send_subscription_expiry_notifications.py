"""
Daily subscription expiry reminders (in-app + push).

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
from accounts.membership_utils import (EXPIRY_NOTIFICATION_TYPE, EXPIRY_NOTIFY_DAYS_BEFORE,
                                       NON_MEMBERSHIP_PLAN_IDS, expiry_days_left,
                                       subscription_expiry_message)
from authentication.models import Profile_notification, Registration1


class Command(BaseCommand):
    help = "Send daily in-app + push reminders before and after subscription expiry, until renewed"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Do not write or send anything")
        parser.add_argument("--profile-id", help="Only this profile")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        now = timezone.now()
        today_start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
        # optional cap on how long after expiry reminders keep coming (None = until renewed)
        max_after = getattr(settings, "SUBSCRIPTION_EXPIRY_MAX_DAYS_AFTER", None)

        qs = (Registration1.objects
              .filter(Status=1, membership_enddate__isnull=False,
                      membership_enddate__lte=now + timedelta(days=EXPIRY_NOTIFY_DAYS_BEFORE + 1))
              .exclude(Plan_id__in=NON_MEMBERSHIP_PLAN_IDS)
              .exclude(Plan_id__isnull=True))
        if options.get("profile_id"):
            qs = qs.filter(ProfileId=options["profile_id"])

        in_window, pushes, created, skipped = [], [], 0, 0
        for user in qs:
            days_left = expiry_days_left(user.membership_enddate, now)
            if days_left > EXPIRY_NOTIFY_DAYS_BEFORE:
                continue
            if max_after is not None and -days_left > max_after:
                continue
            in_window.append(user.ProfileId)
            title, message = subscription_expiry_message(days_left)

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
                               "data": {"type": EXPIRY_NOTIFICATION_TYPE, "days_left": days_left}})

        # renewed profiles (no longer in the window): hide their old reminders
        cleared = 0
        if not dry_run and not options.get("profile_id"):
            cleared = (Profile_notification.objects
                       .filter(notification_type=EXPIRY_NOTIFICATION_TYPE, is_clear=0)
                       .exclude(profile_id__in=in_window)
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