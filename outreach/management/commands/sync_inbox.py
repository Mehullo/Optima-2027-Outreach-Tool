from django.core.management.base import BaseCommand
from outreach.services.inbound_tracker import sync_inbound_emails


class Command(BaseCommand):
    help = "Scan IMAP mailbox for replies and bounced emails"

    def handle(self, *args, **options):
        self.stdout.write("Connecting to mailbox...")
        res = sync_inbound_emails()
        self.stdout.write(
            self.style.SUCCESS(
                f"Sync Complete: {res['checked']} checked | {res['replies']} replies detected | {res['bounces']} bounces tagged"
            )
        )
        if res.get("errors"):
            for err in res["errors"]:
                self.stdout.write(self.style.ERROR(err))
