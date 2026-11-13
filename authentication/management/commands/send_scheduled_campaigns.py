from django.core.management.base import BaseCommand
from django.utils import timezone

from accounts.campaign_utils import run_campaign
from accounts.models import Campaign


class Command(BaseCommand):
    help = "Send scheduled push campaigns whose time has come (run every minute from cron)"

    def handle(self, *args, **options):
        due = Campaign.objects.filter(status="scheduled", scheduled_at__lte=timezone.now())
        for camp in due:
            result = run_campaign(camp.id)
            self.stdout.write(f"Campaign {camp.id} '{camp.campaign_name}': {result.status} "
                              f"(sent {result.sent_count}, failed {result.failed_count})")
        self.stdout.write(f"Checked at {timezone.now()}: {due.count()} due campaign(s)")