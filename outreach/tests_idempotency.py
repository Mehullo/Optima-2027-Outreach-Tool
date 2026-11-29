import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase, Client as HttpClient
from django.utils import timezone

from outreach.mailer import dispatch_single_email, send_outreach_email, IdempotencyError
from outreach.models import Client, CandidateProfile
from outreach.services.campaign_runner import send_single_outreach_target


class SendIdempotencyTestCase(TestCase):
    """
    Validates strict email dispatch idempotency, atomic row locking,
    duplicate prevention, and 3-minute debounce guards.
    """

    def setUp(self):
        self.profile = CandidateProfile.objects.create(
            full_name="Test Sender",
            email="test.sender@example.com",
            institution="IIT Kharagpur",
        )
        self.http_client = HttpClient()

    def test_send_outreach_email_blocks_already_sent_contact(self):
        """send_outreach_email raises IdempotencyError if client status indicates already contacted."""
        client = Client.objects.create(
            company_name="Stanford NLP Lab",
            contact_person="Prof. Christopher Manning",
            email="manning@cs.stanford.edu",
            status=Client.Status.INITIAL_SENT,
            last_contacted_at=timezone.now() - timedelta(days=2),
        )

        with self.assertRaises(IdempotencyError) as ctx:
            send_outreach_email(
                target=client,
                subject="Research Internship Inquiry",
                text_content="Dear Prof. Manning...",
            )
        self.assertIn("already", str(ctx.exception).lower())

    def test_send_outreach_email_blocks_recent_dispatch_within_3_minutes(self):
        """send_outreach_email blocks dispatches if contacted less than 3 minutes ago (debounce)."""
        client = Client.objects.create(
            company_name="Berkeley AI",
            contact_person="Prof. Stuart Russell",
            email="russell@berkeley.edu",
            status=Client.Status.NOT_CONTACTED,
            last_contacted_at=timezone.now() - timedelta(seconds=45),
        )

        with self.assertRaises(IdempotencyError) as ctx:
            send_outreach_email(
                target=client,
                subject="Internship Inquiry",
                text_content="Dear Prof. Russell...",
            )
        self.assertIn("duplicate send blocked", str(ctx.exception).lower())

    def test_send_outreach_email_blocks_in_flight_claim(self):
        """send_outreach_email blocks dispatches if client is actively claimed by another worker."""
        client = Client.objects.create(
            company_name="MIT CSAIL",
            contact_person="Prof. Daniela Rus",
            email="rus@csail.mit.edu",
            status=Client.Status.SENDING,
            send_claimed_at=timezone.now() - timedelta(seconds=20),
        )

        with self.assertRaises(IdempotencyError) as ctx:
            send_outreach_email(
                target=client,
                subject="Internship Inquiry",
                text_content="Dear Prof. Rus...",
            )
        self.assertIn("in progress", str(ctx.exception).lower())

    @patch("outreach.mailer.EmailMultiAlternatives")
    def test_send_outreach_email_calls_send_once_and_sets_initial_sent(self, mock_email_class):
        """Successful dispatch calls msg.send() exactly once and transitions status to INITIAL_SENT."""
        mock_msg = MagicMock()
        mock_msg.send.return_value = 1
        mock_email_class.return_value = mock_msg

        client = Client.objects.create(
            company_name="CMU Robotics",
            contact_person="Prof. Martial Hebert",
            email="hebert@cmu.edu",
            status=Client.Status.NOT_CONTACTED,
            last_contacted_at=None,
        )

        msg_id = send_outreach_email(
            target=client,
            subject="Robotics Inquiry",
            text_content="Dear Prof. Hebert...",
        )

        self.assertEqual(mock_msg.send.call_count, 1)
        client.refresh_from_db()
        self.assertEqual(client.status, Client.Status.INITIAL_SENT)
        self.assertIsNotNone(client.last_contacted_at)
        self.assertTrue(msg_id.startswith("<") and msg_id.endswith(">"))

    @patch("outreach.services.campaign_runner._validate_sender_profile", return_value=None)
    @patch("outreach.services.campaign_runner._send_single_email")
    def test_send_single_outreach_target_runner_idempotency(self, mock_send, mock_validate):
        """send_single_outreach_target rejects already sent contacts and contacts sent within 3 minutes."""
        mock_send.return_value = (True, "Sent")

        client = Client.objects.create(
            company_name="Oxford Robotics",
            contact_person="Prof. Paul Newman",
            email="newman@robots.ox.ac.uk",
            status=Client.Status.NOT_CONTACTED,
            last_contacted_at=None,
            draft_subject="AI Internship",
            draft_body="Dear Prof. Newman...",
        )

        # 1. First send attempt succeeds
        res1 = send_single_outreach_target(target_id=client.pk)
        self.assertTrue(res1["success"])
        self.assertEqual(mock_send.call_count, 1)

        client.refresh_from_db()
        self.assertEqual(client.status, Client.Status.INITIAL_SENT)

        # 2. Immediate second send attempt is blocked by idempotency check
        res2 = send_single_outreach_target(target_id=client.pk)
        self.assertFalse(res2["success"])
        self.assertIn(res2.get("status"), ["already_sent", "debounced"])
        self.assertEqual(mock_send.call_count, 1)  # send was NOT called again

    def test_dispatch_email_view_endpoint_blocks_duplicates(self):
        """POST /api/targets/<id>/send/ returns 400 with duplicate prevention details."""
        client = Client.objects.create(
            company_name="Cambridge AI",
            contact_person="Prof. Carl Rasmussen",
            email="rasmussen@eng.cam.ac.uk",
            status=Client.Status.INITIAL_SENT,
            last_contacted_at=timezone.now() - timedelta(hours=1),
        )

        response = self.http_client.post(
            f"/api/targets/{client.pk}/send/",
            data=json.dumps({"target_id": client.pk}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertEqual(data.get("status"), "already_sent")
        self.assertFalse(data.get("success"))
        self.assertIn("already contacted", data.get("error", ""))

    def test_dispatch_email_view_debounce_check(self):
        """POST /api/targets/<id>/send/ returns 400 debounced if sent within 3 minutes."""
        client = Client.objects.create(
            company_name="ETH Zurich",
            contact_person="Prof. Luc Van Gool",
            email="vangool@vision.ee.ethz.ch",
            status=Client.Status.NOT_CONTACTED,
            last_contacted_at=timezone.now() - timedelta(seconds=60),
        )

        response = self.http_client.post(
            f"/api/targets/{client.pk}/send/",
            data=json.dumps({"target_id": client.pk}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertEqual(data.get("status"), "debounced")
        self.assertFalse(data.get("success"))
        self.assertIn("recently contacted", data.get("error", ""))

    def test_send_single_followup_view_debounce_guard(self):
        """POST /client/<pk>/send-followup/ blocks duplicate dispatches within 3 minutes."""
        client = Client.objects.create(
            company_name="Toronto Vector",
            contact_person="Prof. Geoffrey Hinton",
            email="hinton@cs.toronto.edu",
            status=Client.Status.INITIAL_SENT,
            last_contacted_at=timezone.now() - timedelta(seconds=30),
            followup_count=0,
        )

        with patch("outreach.views._validate_local_mailbox", return_value=(True, "")):
            response = self.http_client.post(
                f"/client/{client.pk}/send-followup/",
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400)
            data = response.json()
            self.assertFalse(data.get("success"))
            self.assertTrue(data.get("debounced"))

    @patch("outreach.mailer.EmailMultiAlternatives.send", return_value=1)
    def test_dispatch_single_email_mutex_and_10min_debounce(self, mock_send):
        """dispatch_single_email invokes send() once, populates last_contacted_at, and blocks immediate repeat with 10-min debounce."""
        client = Client.objects.create(
            company_name="ARTPARK @ IISc",
            contact_person="Raghu Dharmaraju",
            email="raghu@artpark.in",
            status=Client.Status.NOT_CONTACTED,
            last_contacted_at=None,
            draft_subject="Research Internship Inquiry: Robotics & Autonomous Systems | Test Sender, IIT Kharagpur",
            draft_body="Dear Professor Raghu,\n\nMy CV is attached for your review.\n\nBest regards,\nTest Sender",
        )

        # First call dispatches once
        res1 = dispatch_single_email(client.pk)
        self.assertTrue(res1["success"])
        self.assertEqual(mock_send.call_count, 1)

        client.refresh_from_db()
        self.assertEqual(client.status, "SENT")
        self.assertIsNotNone(client.last_contacted_at)

        # Immediate second call is blocked with exact error message
        res2 = dispatch_single_email(client.pk)
        self.assertFalse(res2["success"])
        self.assertEqual(res2["error"], "Duplicate dispatch blocked: email sent minutes ago")
        self.assertEqual(mock_send.call_count, 1)

