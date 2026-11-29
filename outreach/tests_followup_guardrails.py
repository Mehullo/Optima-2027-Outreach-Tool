from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase, Client as HttpClient
from django.urls import reverse
from django.utils import timezone

from outreach.mailer import dispatch_followup_email
from outreach.models import Client, Target
from outreach.services.inbound_tracker import InboundEmailTracker
from outreach.views import get_eligible_followup_targets


class FollowUpGuardrailsTestCase(TestCase):
    """
    Test suite for strict follow-up pipeline guardrails:
    1. Queue Queryset Layer (filtering out Replied, Bounced, Irrelevant, Archived targets)
    2. Pre-flight Dispatch Guardrail (dispatch_followup_email aborts if replied or bounced)
    3. Automated Event De-registration (inbound_tracker resets next_followup_due and marks status)
    4. UI Safeguards (disabled buttons and non-selectable checkboxes)
    """

    def setUp(self):
        self.http_client = HttpClient()
        self.now = timezone.now()

        # Eligible candidate: Initial Sent 5 days ago, stage 0, unreplied, unbounced
        self.eligible_target = Client.objects.create(
            company_name="MIT CSAIL",
            contact_person="Prof. Leslie Kaelbling",
            email="leslie@csail.mit.edu",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.INITIAL_SENT,
            last_contacted_at=self.now - timedelta(days=5),
            next_followup_due_at=self.now - timedelta(days=2),
            followup_count=0,
            followup_stage=0,
        )

        # Replied candidate
        self.replied_target = Client.objects.create(
            company_name="Stanford NLP",
            contact_person="Prof. Christopher Manning",
            email="manning@cs.stanford.edu",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.REPLIED,
            has_replied=True,
            replied_at=self.now - timedelta(days=1),
            last_contacted_at=self.now - timedelta(days=6),
            followup_count=0,
            followup_stage=0,
        )

        # Bounced candidate
        self.bounced_target = Client.objects.create(
            company_name="Berkeley AI",
            contact_person="Prof. Stuart Russell",
            email="russell@berkeley.edu",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.BOUNCED,
            bounced_at=self.now - timedelta(days=1),
            bounce_reason="550 5.1.1 User unknown",
            last_contacted_at=self.now - timedelta(days=7),
            followup_count=0,
            followup_stage=0,
        )

        # Irrelevant candidate
        self.irrelevant_target = Client.objects.create(
            company_name="Oxford Robotics",
            contact_person="Prof. Paul Newman",
            email="newman@robots.ox.ac.uk",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.INITIAL_SENT,
            relevance_status=Client.RelevanceStatus.IRRELEVANT,
            last_contacted_at=self.now - timedelta(days=5),
            followup_count=0,
            followup_stage=0,
        )

        # Archived candidate
        self.archived_target = Client.objects.create(
            company_name="Cambridge AI",
            contact_person="Prof. Carl Rasmussen",
            email="rasmussen@eng.cam.ac.uk",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.ARCHIVED,
            last_contacted_at=self.now - timedelta(days=5),
            followup_count=0,
            followup_stage=0,
        )

    def test_get_eligible_followup_targets_strictly_excludes_ineligible(self):
        """Queue Queryset Layer: Excludes REPLIED, BOUNCED, IRRELEVANT, and ARCHIVED targets."""
        qs = get_eligible_followup_targets()
        eligible_pks = set(qs.values_list("pk", flat=True))

        self.assertIn(self.eligible_target.pk, eligible_pks)
        self.assertNotIn(self.replied_target.pk, eligible_pks)
        self.assertNotIn(self.bounced_target.pk, eligible_pks)
        self.assertNotIn(self.irrelevant_target.pk, eligible_pks)
        self.assertNotIn(self.archived_target.pk, eligible_pks)

        # Assert no status REPLIED or BOUNCED can ever exist in the queryset
        self.assertFalse(qs.filter(status=Client.Status.REPLIED).exists())
        self.assertFalse(qs.filter(status=Client.Status.BOUNCED).exists())
        self.assertFalse(qs.filter(has_replied=True).exists())
        self.assertFalse(qs.filter(replied_at__isnull=False).exists())
        self.assertFalse(qs.filter(bounced_at__isnull=False).exists())

    def test_is_followup_due_property_excludes_replied_and_bounced(self):
        """Model property is_followup_due returns False for replied or bounced targets."""
        self.assertTrue(self.eligible_target.is_followup_due)
        self.assertFalse(self.replied_target.is_followup_due)
        self.assertFalse(self.bounced_target.is_followup_due)
        self.assertFalse(self.irrelevant_target.is_followup_due)
        self.assertFalse(self.archived_target.is_followup_due)

    @patch("outreach.tasks._send_single_email")
    def test_preflight_dispatch_guardrail_blocks_replied(self, mock_send):
        """Execution Layer: dispatch_followup_email blocks sending to replied targets."""
        res = dispatch_followup_email(self.replied_target.pk)
        self.assertFalse(res["success"])
        self.assertIn("already replied", res["error"].lower())
        mock_send.assert_not_called()

    @patch("outreach.tasks._send_single_email")
    def test_preflight_dispatch_guardrail_blocks_bounced(self, mock_send):
        """Execution Layer: dispatch_followup_email blocks sending to bounced targets."""
        res = dispatch_followup_email(self.bounced_target.pk)
        self.assertFalse(res["success"])
        self.assertIn("undeliverable/bounced", res["error"].lower())
        mock_send.assert_not_called()

    @patch("outreach.tasks._send_single_email")
    def test_send_single_followup_view_blocks_replied_and_bounced(self, mock_send):
        """View Layer: POST /client/<pk>/send-followup/ returns 400 for replied or bounced."""
        with patch("outreach.views._validate_local_mailbox", return_value=(True, "")):
            # 1. Attempt follow-up to replied target
            resp_replied = self.http_client.post(
                reverse("outreach:send_single_followup", args=[self.replied_target.pk]),
                content_type="application/json",
            )
            self.assertEqual(resp_replied.status_code, 400)
            data_replied = resp_replied.json()
            self.assertFalse(data_replied["success"])
            self.assertTrue(data_replied.get("blocked"))
            self.assertIn("already replied", data_replied["error"].lower())

            # 2. Attempt follow-up to bounced target
            resp_bounced = self.http_client.post(
                reverse("outreach:send_single_followup", args=[self.bounced_target.pk]),
                content_type="application/json",
            )
            self.assertEqual(resp_bounced.status_code, 400)
            data_bounced = resp_bounced.json()
            self.assertFalse(data_bounced["success"])
            self.assertTrue(data_bounced.get("blocked"))
            self.assertIn("undeliverable/bounced", data_bounced["error"].lower())

            mock_send.assert_not_called()

    def test_inbound_reply_and_bounce_event_deregistration(self):
        """Scheduler / Inbound Tracker Layer: Logging reply/bounce resets next_followup_due and marks status."""
        test_client = Client.objects.create(
            company_name="Columbia University",
            contact_person="Prof. John Doe",
            email="johndoe@columbia.edu",
            status=Client.Status.INITIAL_SENT,
            last_contacted_at=self.now - timedelta(days=4),
            next_followup_due_at=self.now + timedelta(days=3),
            next_followup_at=self.now + timedelta(days=3),
        )

        from email.message import EmailMessage
        msg = EmailMessage()
        msg["From"] = "johndoe@columbia.edu"
        msg["Subject"] = "Re: Research Inquiry"
        msg["Message-ID"] = "<reply-columbia-123@columbia.edu>"
        msg["Date"] = "Wed, 11 Nov 2026 12:00:00 +0000"
        msg.set_content("Thanks for reaching out! Let us schedule a chat.")

        # Simulate inbound reply processing
        tracker = InboundEmailTracker()
        res = tracker.process_message(msg)
        self.assertEqual(res.get("type"), "reply")

        test_client.refresh_from_db()
        self.assertEqual(test_client.status, Client.Status.REPLIED)
        self.assertTrue(test_client.has_replied)
        self.assertIsNotNone(test_client.replied_at)
        self.assertIsNone(test_client.next_followup_due_at)
        self.assertIsNone(test_client.next_followup_at)
        self.assertIsNone(test_client.next_followup_due)

    def test_followup_queue_ui_and_dashboard_badges(self):
        """UI Layer: followup_queue view and dashboard render correct counters and disabled button states."""
        resp = self.http_client.get(reverse("outreach:followup_queue"))
        self.assertEqual(resp.status_code, 200)

        # Replied and bounced targets must not appear in the candidate list
        rendered_candidates = resp.context["candidates"]
        rendered_pks = [c.pk for c in rendered_candidates]
        self.assertIn(self.eligible_target.pk, rendered_pks)
        self.assertNotIn(self.replied_target.pk, rendered_pks)
        self.assertNotIn(self.bounced_target.pk, rendered_pks)

        # Dashboard follow-up due badge count must only count strictly eligible contacts
        resp_dash = self.http_client.get(reverse("outreach:dashboard"))
        self.assertEqual(resp_dash.status_code, 200)
        self.assertEqual(resp_dash.context["dashboard_stats"]["followups_due_count"], 1)

    @patch("outreach.tasks._send_single_email")
    def test_preflight_autosync_blocks_followup_when_reply_discovered(self, mock_send):
        """Pre-flight sync inside dispatch_followup_email catches fresh replies and blocks follow-up."""
        def fake_sync(*args, **kwargs):
            Client.objects.filter(pk=self.eligible_target.pk).update(
                status=Client.Status.REPLIED,
                has_replied=True,
                replied_at=timezone.now(),
                next_followup_due_at=None,
            )
            return {"status": "success", "replies": 1, "bounces": 0}

        with patch("outreach.services.inbound_tracker.sync_inbound_emails", side_effect=fake_sync) as mock_sync:
            res = dispatch_followup_email(self.eligible_target.pk)
            self.assertTrue(mock_sync.called)
            self.assertFalse(res["success"])
            self.assertIn("Follow-up blocked", res["error"])
            mock_send.assert_not_called()

    def test_tier3_subject_and_root_domain_alias_reply_matching(self):
        """Tier 3 matches a reply from an institutional alias (keshari@iitb.ac.in vs keshari@math.iitb.ac.in)."""
        from email.message import EmailMessage

        prof = Client.objects.create(
            company_name="IIT Bombay",
            contact_person="Prof. Manoj K. Keshari",
            email="keshari@math.iitb.ac.in",
            status=Client.Status.INITIAL_SENT,
            draft_subject="Research Internship Inquiry | Test Sender",
            last_contacted_at=self.now - timedelta(days=4),
            next_followup_due_at=self.now - timedelta(days=1),
        )

        msg = EmailMessage()
        msg["From"] = "keshari@iitb.ac.in"
        msg["Subject"] = "Re: Research Internship Inquiry | Test Sender"
        msg["Message-ID"] = "<alias-reply-001@iitb.ac.in>"
        msg.set_content("Sure, please share your availability.")

        tracker = InboundEmailTracker()
        res = tracker.process_message(msg)
        self.assertEqual(res.get("type"), "reply")

        prof.refresh_from_db()
        self.assertEqual(prof.status, Client.Status.REPLIED)
        self.assertTrue(prof.has_replied)
        self.assertIsNone(prof.next_followup_due_at)
        self.assertFalse(prof.is_followup_due)

    @patch("outreach.services.inbound_tracker.sync_inbound_emails_with_cooldown")
    def test_followup_queue_get_triggers_autosync_with_cooldown(self, mock_cooldown_sync):
        """GET /followup-queue/ triggers sync_inbound_emails_with_cooldown before rendering."""
        mock_cooldown_sync.return_value = {"status": "skipped_cooldown", "replies": 0, "bounces": 0}
        resp = self.http_client.get(reverse("outreach:followup_queue"))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(mock_cooldown_sync.called)
