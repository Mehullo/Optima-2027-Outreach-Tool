"""
Unit tests for Persistent Campaign Queue Recovery ('Sending' state resumption),
Global Live Progress Tracker Banner (#activeTaskTrackerBar),
Single-Target Chunked Outreach Dispatch (/api/campaign/send-next/),
and Chunked Inbox Sync (/api/sync-inbox/init/ & /api/sync-inbox/chunk/).
"""
import json
from unittest.mock import MagicMock, patch

from django.test import Client as TestClient, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from outreach.models import CampaignRun, Client, OutboundEmail
from outreach.services.relevancy_screener import get_screenable_targets


@override_settings(
    EMAIL_HOST_USER="test_sender@iitkgp.ac.in",
    EMAIL_HOST_PASSWORD="test_app_password",
    ALLOW_STATIC_EMAIL_FALLBACK=True,
)
class QueueRecoveryAndLiveTrackerTests(TestCase):
    def setUp(self):
        self.http_client = TestClient()
        self.run = CampaignRun.objects.create(
            total=3,
            processed=1,
            sent=1,
            status=CampaignRun.RunStatus.RUNNING,
        )

        # Contact 1: Stranded in 'Sending' with existing draft
        self.stranded_with_draft = Client.objects.create(
            company_name="MIT",
            contact_person="Prof. Alice Smith",
            email="alice@mit.edu",
            industry="Operations Research",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.SENDING,
            last_contacted_at=None,
            draft_subject="Research Inquiry — Stochastic Optimization",
            draft_body="Dear Professor Smith,\n\nI would love to contribute to your group.\n\nBest regards,\nTest Sender",
            send_claimed_at=timezone.now(),
            send_claimed_by=self.run,
        )

        # Contact 2: Stranded in 'Sending' without draft
        self.stranded_no_draft = Client.objects.create(
            company_name="Stanford University",
            contact_person="Prof. Bob Jones",
            email="bob@stanford.edu",
            industry="Industrial Engineering",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.SENDING,
            last_contacted_at=None,
            send_claimed_at=timezone.now(),
            send_claimed_by=self.run,
        )

        # Contact 3: Already Initial Sent (should NOT be treated as stranded)
        self.already_sent = Client.objects.create(
            company_name="ETH Zurich",
            contact_person="Prof. Clara Oswald",
            email="clara@ethz.ch",
            industry="Supply Chain",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.INITIAL_SENT,
            last_contacted_at=timezone.now(),
        )

    def test_dashboard_renders_queue_recovery_banner_and_active_tracker_bar(self):
        """Dashboard renders #queueRecoveryBanner when stranded 'Sending' contacts exist and includes #activeTaskTrackerBar."""
        resp = self.http_client.get(reverse("outreach:dashboard"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        self.assertIn('id="queueRecoveryBanner"', html)
        self.assertIn("Interrupted Outreach Queue Detected", html)
        self.assertIn("resumeInterruptedQueue()", html)
        self.assertIn("resetSendingToReady()", html)

        # Verify sticky top-of-tab live progress bar elements
        self.assertIn('id="activeTaskTrackerBar"', html)
        self.assertIn('id="trackerSpinner"', html)
        self.assertIn('id="trackerTitle"', html)
        self.assertIn('id="trackerStatusText"', html)
        self.assertIn('id="trackerCounterBadge"', html)
        self.assertIn('id="trackerPauseBtn"', html)
        self.assertIn('id="trackerProgressBar"', html)
        self.assertIn('id="trackerMicroLog"', html)

        # Verify individual row Send button is rendered for stranded 'Sending' contacts
        self.assertIn(f'id="send-row-btn-{self.stranded_with_draft.pk}"', html)
        self.assertIn(f'id="send-row-btn-{self.stranded_no_draft.pk}"', html)

    def test_resume_campaign_queue_api_returns_stranded_sending_contacts(self):
        """POST /api/campaign/resume-queue/ returns only 'Sending' contacts with last_contacted_at=None."""
        resp = self.http_client.post(
            reverse("outreach:resume_campaign_queue_api"),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["count"], 2)
        self.assertEqual(
            set(data["target_ids"]),
            {self.stranded_with_draft.pk, self.stranded_no_draft.pk},
        )

    def test_unlock_sending_targets_api_restores_draft_and_ready_states_non_destructively(self):
        """POST /api/campaign/unlock-sending/ flips stranded contacts to Draft Generated or Not Contacted without data loss."""
        total_before = Client.objects.count()
        resp = self.http_client.post(
            reverse("outreach:unlock_sending_targets_api"),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["unlocked_count"], 2)

        # Zero contacts lost
        self.assertEqual(Client.objects.count(), total_before)

        self.stranded_with_draft.refresh_from_db()
        self.stranded_no_draft.refresh_from_db()

        self.assertEqual(self.stranded_with_draft.status, Client.Status.DRAFT_GENERATED)
        self.assertIsNone(self.stranded_with_draft.send_claimed_at)
        self.assertIsNone(self.stranded_with_draft.send_claimed_by)
        self.assertIn("Stochastic Optimization", self.stranded_with_draft.draft_subject)

        self.assertEqual(self.stranded_no_draft.status, Client.Status.NOT_CONTACTED)
        self.assertIsNone(self.stranded_no_draft.send_claimed_at)
        self.assertIsNone(self.stranded_no_draft.send_claimed_by)

    @patch("outreach.services.campaign_runner._send_single_email")
    def test_send_next_campaign_target_marks_sent_only_after_smtp_success(self, mock_send):
        """POST /api/campaign/send-next/ transitions status to Initial Sent and sets last_contacted_at only when SMTP succeeds."""
        mock_send.return_value = (True, "OK")

        resp = self.http_client.post(
            reverse("outreach:send_next_campaign_target_api"),
            data=json.dumps({"target_id": self.stranded_with_draft.pk}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["client_status"], Client.Status.INITIAL_SENT)

        self.stranded_with_draft.refresh_from_db()
        self.assertEqual(self.stranded_with_draft.status, Client.Status.INITIAL_SENT)
        self.assertIsNotNone(self.stranded_with_draft.last_contacted_at)
        self.assertIsNone(self.stranded_with_draft.send_claimed_at)

        outbound = OutboundEmail.objects.filter(client=self.stranded_with_draft).first()
        self.assertIsNotNone(outbound)
        self.assertEqual(outbound.status, OutboundEmail.DeliveryStatus.SENT)

    @patch("outreach.services.campaign_runner._send_single_email")
    def test_send_next_campaign_target_never_marks_sent_on_smtp_failure(self, mock_send):
        """If SMTP delivery fails, contact is NEVER falsely marked as Sent and last_contacted_at remains None."""
        mock_send.return_value = (False, "SMTP connection timed out")

        resp = self.http_client.post(
            reverse("outreach:send_next_campaign_target_api"),
            data=json.dumps({"target_id": self.stranded_with_draft.pk}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertFalse(data["success"])

        self.stranded_with_draft.refresh_from_db()
        self.assertEqual(self.stranded_with_draft.status, Client.Status.SENDING)
        self.assertIsNone(self.stranded_with_draft.last_contacted_at)

    def test_relevancy_screener_includes_sending_targets(self):
        """get_screenable_targets() includes UNCHECKED contacts in 'Sending' status alongside 'Initial Sent' and unsent."""
        qs = get_screenable_targets()
        ids = set(qs.values_list("id", flat=True))
        self.assertIn(self.stranded_with_draft.pk, ids)
        self.assertIn(self.stranded_no_draft.pk, ids)
        self.assertIn(self.already_sent.pk, ids)

    @patch("outreach.services.inbound_tracker.imaplib.IMAP4_SSL")
    def test_chunked_inbox_sync_init_and_chunk_endpoints(self, mock_imap_cls):
        """POST /api/sync-inbox/init/ and /api/sync-inbox/chunk/ support real-time chunked IMAP scanning."""
        mock_mail = MagicMock()
        mock_imap_cls.return_value = mock_mail
        mock_mail.login.return_value = ("OK", [b"Logged in"])
        mock_mail.select.return_value = ("OK", [b"2"])
        mock_mail.search.return_value = ("OK", [b"101 102"])

        init_resp = self.http_client.post(
            reverse("outreach:sync_inbox_init_api"),
            content_type="application/json",
        )
        self.assertEqual(init_resp.status_code, 200)
        init_data = init_resp.json()
        self.assertTrue(init_data["success"])
        self.assertEqual(init_data["total"], 2)
        self.assertEqual(init_data["msg_nums"], ["102", "101"])

        raw_reply = (
            b"From: clara@ethz.ch\r\n"
            b"To: test_sender@iitkgp.ac.in\r\n"
            b"Subject: Re: Research Internship\r\n"
            b"Message-ID: <reply-999@ethz.ch>\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
            b"Thank you for reaching out! Let us schedule a call."
        )
        mock_mail.fetch.return_value = ("OK", [(b"102 (RFC822)", raw_reply)])

        chunk_resp = self.http_client.post(
            reverse("outreach:sync_inbox_chunk_api"),
            data=json.dumps({"msg_nums": ["102"], "folder": init_data["folder"]}),
            content_type="application/json",
        )
        self.assertEqual(chunk_resp.status_code, 200)
        chunk_data = chunk_resp.json()
        self.assertTrue(chunk_data["success"])
        self.assertEqual(chunk_data["checked"], 1)
        self.assertEqual(chunk_data["replies"], 1)

        self.already_sent.refresh_from_db()
        self.assertEqual(self.already_sent.status, Client.Status.REPLIED)
        self.assertTrue(self.already_sent.has_replied)
