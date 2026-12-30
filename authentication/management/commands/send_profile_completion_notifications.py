"""
Monthly "complete your profile" reminders (in-app bell + push) for profiles BELOW 80% complete.
Profiles at 80% or more get nothing (no bell, no push).

Run once a month from cron, e.g. the 1st of every month at 10 AM:
    0 10 1 * * cd /path/to/project && /path/to/venv/bin/python manage.py send_profile_completion_notifications

Test options:
    --dry-run              only print who would be notified
    --profile-id VM56645   run for one profile only
    --force                ignore the "already sent this month" check (for testing)
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts.campaign_utils import EXPO_BATCH_SIZE, normalize_token, send_expo_batch
from authentication.models import Profile_notification, Registration1
from authentication.views import calculate_points_and_get_empty_fields

NOTIFICATION_TYPE = "profile_completion"
TITLE = "Complete your profile"
MIN_COMPLETION = 80   # reminders go only to profiles BELOW this percentage
MONTH_GUARD_DAYS = 27  # one reminder per month: skip if one was already created in the last 27 days


def completion_message(percent):
    return (f"Your profile is {percent}% complete. Complete your profile to increase "
            f"your visibility and discover more suitable matches.")


class Command(BaseCommand):
    help = "Monthly in-app + push reminder for users whose profile completion is below 80%"

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Do not write or send anything")
        parser.add_argument("--profile-id", help="Only this profile")
        parser.add_argument("--force", action="store_true", help="Ignore the once-a-month check")

    def handle(self, *args, **options):
        dry_run, force = options["dry_run"], options["force"]
        now = timezone.now()
        month_ago = now - timedelta(days=MONTH_GUARD_DAYS)

        users = Registration1.objects.filter(Status=1)
        if options.get("profile_id"):
            users = users.filter(ProfileId=options["profile_id"])

        pushes, checked, incomplete, created, skipped, completed_cleared = [], 0, 0, 0, 0, 0
        for user in users:
            checked += 1
            try:
                # latest percentage, same calculation the app uses
                percent = int(calculate_points_and_get_empty_fields(user.ProfileId)["completion_percentage"])
            except Exception as exc:
                self.stdout.write(f"{user.ProfileId}: could not calculate ({exc})")
                continue

            if percent >= MIN_COMPLETION:
                # profile is 80% or more: no reminder, hide any old one from the bell
                if not dry_run:
                    completed_cleared += Profile_notification.objects.filter(
                        profile_id=user.ProfileId, notification_type=NOTIFICATION_TYPE, is_clear=0
                    ).update(is_clear=1)
                continue

            incomplete += 1
            if not force and Profile_notification.objects.filter(
                    profile_id=user.ProfileId, notification_type=NOTIFICATION_TYPE,
                    created_at__gte=month_ago).exists():
                skipped += 1
                continue

            message = completion_message(percent)
            self.stdout.write(f"{user.ProfileId}: {message}")
            if dry_run:
                continue

            # in-app: keep only the latest reminder in the bell
            Profile_notification.objects.filter(
                profile_id=user.ProfileId, notification_type=NOTIFICATION_TYPE, is_clear=0
            ).update(is_clear=1)
            Profile_notification.objects.create(
                profile_id=user.ProfileId, from_profile_id=user.ProfileId,
                notification_type=NOTIFICATION_TYPE, message_titile=TITLE, to_message=message,
                is_read=0, created_at=now)
            created += 1

            token = normalize_token(user.fcm_token)
            if token:
                pushes.append({"to": token, "title": TITLE, "body": message, "sound": "default",
                               "data": {"type": NOTIFICATION_TYPE, "completion_percentage": percent}})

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
            f"{'DRY RUN - ' if dry_run else ''}checked: {checked}, incomplete (<80%): {incomplete}, "
            f"in-app created: {created}, already sent this month: {skipped}, push sent: {sent}, "
            f"push failed: {failed}, completed profiles whose old reminder was cleared: {completed_cleared}")