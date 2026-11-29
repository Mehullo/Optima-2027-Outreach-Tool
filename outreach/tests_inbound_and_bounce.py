"""
Unit and integration tests for Inbound Reply Tracking, Automated Bounce Detection,
and Bulk Purge of Bounced / Undeliverable Contacts.
"""
from email.message import EmailMessage
import io
import json
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import Client as TestClient, TestCase
from django.urls import reverse
from django.utils import timezone

from outreach.mailer import send_outreach_email
from outreach.models import Client, EmailReply, OutboundEmail, Target
from outreach.services.inbound_tracker import (
    InboundEmailTracker,
    clean_email_str,
    extract_bounce_details,
    is_bounce_email,
    sync_inbound_emails,
    sync_inbox,
)


class InboundAndBounceTrackingTests(TestCase):
    def setUp(self):
        self.http_client = TestClient()

        # Contact 1: Active contacted target that will receive a bounce
        self.bounced_target = Client.objects.create(
            company_name="Stanford University",
            contact_person="Prof. Fake Name",
            email="nonexistent.professor@stanford.test",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.INITIAL_SENT,
        )

        # Contact 2: Active contacted target that will receive a reply
        self.replied_target = Client.objects.create(
            company_name="MIT Media Lab",
            contact_person="Prof. Dava Newman",
            email="dnewman@mit.test",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.INITIAL_SENT,
            last_message_id="<outbound-msg-12345@iitkgp.ac.in>",
        )
        self.outbound_email = OutboundEmail.objects.create(
            client=self.replied_target,
            recipient=self.replied_target.email,
            subject="Research Internship Inquiry: Aerospace Modeling | Test Sender, IIT Kharagpur",
            body="Dear Professor Newman, I would love to contribute to your group...",
            status=OutboundEmail.DeliveryStatus.SENT,
            message_id="<outbound-msg-12345@iitkgp.ac.in>",
            sent_at=timezone.now(),
        )

        # Contact 3: Healthy target that should remain untouched
        self.healthy_target = Client.objects.create(
            company_name="Berkeley AI Research",
            contact_person="Prof. Pieter Abbeel",
            email="pabbeel@berkeley.test",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.INITIAL_SENT,
        )

    def test_send_outreach_email_captures_message_id(self):
        """Test that send_outreach_email explicitly attaches and records Message-ID to Target."""
        target = Client.objects.create(
            company_name="CMU Robotics",
            contact_person="Prof. Chris Atkeson",
            email="cga@cmu.test",
            status=Client.Status.DRAFT_GENERATED,
        )
        with (
            patch("outreach.mailer.validate_recipient_email", return_value=(True, "OK")),
            patch("django.core.mail.EmailMultiAlternatives.send") as mock_send,
        ):
            mock_send.return_value = 1
            msg_id = send_outreach_email(
                target=target,
                subject="Internship Inquiry | Test Sender",
                html_content="<p>Test HTML</p>",
                text_content="Test Text",
            )
            self.assertTrue(msg_id.startswith("<"))
            self.assertTrue(msg_id.endswith(">"))
            target.refresh_from_db()
            self.assertEqual(target.last_message_id, msg_id)
            self.assertEqual(target.status, Client.Status.INITIAL_SENT)
            self.assertIsNotNone(target.last_contacted_at)

    def test_clean_email_str(self):
        """Test clean_email_str utility parses and normalizes diverse email formats."""
        self.assertEqual(clean_email_str("  Prof. Dava Newman <DNewman@mit.test> "), "dnewman@mit.test")
        self.assertEqual(clean_email_str("student+test@iitkgp.ac.in"), "student+test@iitkgp.ac.in")
        self.assertEqual(clean_email_str(""), "")
        self.assertEqual(clean_email_str(None), "")

    def test_bounce_detection_mailer_daemon_and_reason_extraction(self):
        """Simulate a 550 User unknown bounce message from mailer-daemon@googlemail.com."""
        msg = EmailMessage()
        msg["From"] = "Mail Delivery Subsystem <mailer-daemon@googlemail.com>"
        msg["To"] = "test.sender@optima-example.org"
        msg["Subject"] = "Delivery Status Notification (Failure)"
        msg["Final-Recipient"] = f"rfc822; {self.bounced_target.email}"
        msg.set_content(
            f"** Address not found **\n\n"
            f"Your message wasn't delivered to {self.bounced_target.email} because the address couldn't be found, "
            f"or is unable to receive mail.\n\n"
            f"The response from the remote server was:\n"
            f"550 5.1.1 The email account that you tried to reach does not exist. Please try double-checking the recipient's email address."
        )

        self.assertTrue(is_bounce_email(msg["From"], msg["Subject"], msg.get_content()))

        tracker = InboundEmailTracker(method="imap")
        res = tracker.process_message(msg, user_email="test.sender@optima-example.org")

        self.assertEqual(res.get("type"), "bounce")
        self.assertEqual(res.get("email"), self.bounced_target.email)

        # Verify DB updates on target
        self.bounced_target.refresh_from_db()
        self.assertEqual(self.bounced_target.status, Client.Status.BOUNCED)
        self.assertIsNotNone(self.bounced_target.bounced_at)
        self.assertIn("550", self.bounced_target.bounce_reason)
        # Ensure follow-up is permanently disabled
        self.assertFalse(self.bounced_target.is_followup_due)

    def test_reply_detection_and_threading(self):
        """Simulate a genuine reply matching In-Reply-To header."""
        msg = EmailMessage()
        msg["From"] = "Prof. Dava Newman <dnewman@mit.test>"
        msg["To"] = "test.sender@optima-example.org"
        msg["Subject"] = "Re: Research Internship Inquiry: Aerospace Modeling | Test Sender, IIT Kharagpur"
        msg["In-Reply-To"] = "<outbound-msg-12345@iitkgp.ac.in>"
        msg["References"] = "<outbound-msg-12345@iitkgp.ac.in>"
        msg["Message-ID"] = "<reply-inbound-67890@mit.edu>"
        msg.set_content(
            "Hi Test,\n\nThanks for reaching out! Your background in modeling sounds interesting. "
            "I'd be glad to schedule a brief 10-minute call this Thursday to discuss ongoing projects."
        )

        self.assertFalse(is_bounce_email(msg["From"], msg["Subject"], msg.get_content()))

        tracker = InboundEmailTracker(method="imap")
        res = tracker.process_message(msg, user_email="test.sender@optima-example.org")

        self.assertEqual(res.get("type"), "reply")
        self.assertEqual(res.get("email"), self.replied_target.email)

        # Verify DB updates on target
        self.replied_target.refresh_from_db()
        self.assertEqual(self.replied_target.status, Client.Status.REPLIED)
        self.assertTrue(self.replied_target.has_replied)
        self.assertIsNotNone(self.replied_target.replied_at)
        self.assertIsNotNone(self.replied_target.last_reply_at)
        self.assertIn("Thanks for reaching out", self.replied_target.reply_snippet)
        # Ensure follow-up is permanently disabled
        self.assertFalse(self.replied_target.is_followup_due)

        # Verify EmailReply record creation
        reply_record = EmailReply.objects.filter(message_id="<reply-inbound-67890@mit.edu>").first()
        self.assertIsNotNone(reply_record)
        self.assertEqual(reply_record.client, self.replied_target)
        self.assertEqual(reply_record.outbound_email, self.outbound_email)

    def test_sync_inbound_emails_with_mocked_imap(self):
        """Test sync_inbound_emails parses both bounce and fallback From: reply."""
        # Create raw bounce email bytes
        bounce_msg = EmailMessage()
        bounce_msg["From"] = "Mail Delivery Subsystem <mailer-daemon@googlemail.com>"
        bounce_msg["To"] = "test.sender@optima-example.org"
        bounce_msg["Subject"] = "Delivery Status Notification (Failure)"
        bounce_msg["X-Failed-Recipients"] = self.bounced_target.email
        bounce_msg.set_content("550 Address not found")
        bounce_bytes = bounce_msg.as_bytes()

        # Create raw reply email bytes with missing In-Reply-To (testing Layer 2 From fallback)
        reply_msg = EmailMessage()
        reply_msg["From"] = "Prof. Pieter Abbeel <pabbeel@berkeley.test>"
        reply_msg["To"] = "test.sender@optima-example.org"
        reply_msg["Subject"] = "Interested in your profile"
        reply_msg["Message-ID"] = "<msg-reply-abbeel-999@berkeley.edu>"
        reply_msg.set_content("Hello Test, happy to chat next week.")
        reply_bytes = reply_msg.as_bytes()

        # Mock IMAP connection
        mock_imap = MagicMock()
        mock_imap.select.return_value = ("OK", [b"150"])
        mock_imap.search.return_value = ("OK", [b"1 2"])

        def mock_fetch(num, spec):
            if num == b"1":
                return ("OK", [(b"1 (RFC822)", bounce_bytes)])
            elif num == b"2":
                return ("OK", [(b"2 (RFC822)", reply_bytes)])
            return ("NO", [])

        mock_imap.fetch.side_effect = mock_fetch

        with patch("imaplib.IMAP4_SSL", return_value=mock_imap):
            res = sync_inbound_emails({
                "mailbox_email": "test@gmail.com",
                "mailbox_password": "app-password-123",
                "imap_host": "imap.gmail.com",
                "imap_port": 993,
            })

            self.assertEqual(res["checked"], 2)
            self.assertEqual(res["bounces"], 1)
            self.assertEqual(res["replies"], 1)

            # Verify target updates
            self.bounced_target.refresh_from_db()
            self.assertEqual(self.bounced_target.status, Client.Status.BOUNCED)

            self.healthy_target.refresh_from_db()
            self.assertEqual(self.healthy_target.status, Client.Status.REPLIED)
            self.assertTrue(self.healthy_target.has_replied)

    def test_sync_inbox_management_command(self):
        """Test management command 'python manage.py sync_inbox' executes cleanly."""
        out = io.StringIO()
        with patch("outreach.services.inbound_tracker.sync_inbound_emails") as mock_sync:
            mock_sync.return_value = {
                "checked": 15,
                "replies": 2,
                "bounces": 1,
                "errors": [],
            }
            call_command("sync_inbox", stdout=out)
            output = out.getvalue()
            self.assertIn("Connecting to mailbox...", output)
            self.assertIn("Sync Complete: 15 checked | 2 replies detected | 1 bounces tagged", output)

    def test_sync_inbox_api_endpoint(self):
        """Test /api/sync-inbox/ returns JSON summary."""
        url = reverse("outreach:sync_inbox_api")
        response = self.http_client.post(url)
        self.assertIn(response.status_code, [200, 500])
        data = response.json()
        self.assertIn("replies_detected", data)
        self.assertIn("bounces_detected", data)
        self.assertIn("checked", data)

    def test_purge_bounced_contacts_endpoint(self):
        """Test one-click bulk deletion of only bounced/undeliverable contacts."""
        # Mark target as bounced
        self.bounced_target.status = Client.Status.BOUNCED
        self.bounced_target.bounced_at = timezone.now()
        self.bounced_target.bounce_reason = "Address not found / 550 User unknown"
        self.bounced_target.save()

        # Add a second bounced contact
        bounced_target2 = Client.objects.create(
            company_name="Harvard University",
            contact_person="Prof. Dead Email",
            email="dead.address@harvard.test",
            status=Client.Status.BOUNCED,
            bounce_reason="Recipient address rejected: User unknown",
        )

        initial_count = Client.objects.count()
        self.assertEqual(Client.objects.filter(status=Client.Status.BOUNCED).count(), 2)

        # Call purge endpoint
        url = reverse("outreach:purge_bounced_contacts")
        response = self.http_client.post(url, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["deleted_count"], 2)

        # Verify bounced contacts are deleted
        self.assertFalse(Client.objects.filter(pk=self.bounced_target.pk).exists())
        self.assertFalse(Client.objects.filter(pk=bounced_target2.pk).exists())

        # Verify healthy targets remain completely untouched (Zero Data Loss)
        self.assertTrue(Client.objects.filter(pk=self.replied_target.pk).exists())
        self.assertTrue(Client.objects.filter(pk=self.healthy_target.pk).exists())
        self.assertEqual(Client.objects.count(), initial_count - 2)

    def test_dashboard_bounced_filter_and_badges(self):
        """Test dashboard status filter for Bounced and rendering of high-contrast red badge."""
        self.bounced_target.status = Client.Status.BOUNCED
        self.bounced_target.bounce_reason = "550 5.1.1 User unknown"
        self.bounced_target.save()

        # Filter dashboard by Bounced
        url = f"{reverse('outreach:dashboard')}?status=Bounced"
        response = self.http_client.get(url)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")

        # Bounced contact should be visible, others filtered out
        self.assertIn("Prof. Fake Name", content)
        self.assertNotIn("Prof. Pieter Abbeel", content)

        # Red badge & reason tooltip present
        self.assertIn("⛔ Bounced", content)
        self.assertIn("550 5.1.1 User unknown", content)
        self.assertIn("Delete All Bounced", content)

    def test_qmail_send_bounce_extraction_and_deregistration(self):
        """Test qmail-send failure notice parsing and immediate follow-up cancellation."""
        from datetime import timedelta
        from outreach.services.inbound_tracker import (
            InboundEmailTracker,
            extract_bounced_addresses,
            is_bounce_email,
        )

        target = Client.objects.create(
            company_name="IIT Bombay",
            contact_person="Prof. Test Bounce",
            email="ajiyvr@cse.iitb.ac.in",
            status=Client.Status.INITIAL_SENT,
            last_contacted_at=timezone.now() - timedelta(days=4),
            next_followup_due_at=timezone.now() - timedelta(days=1),
        )

        raw_qmail_body = (
            "Hi. This is the qmail-send program at mailrly2.iitb.ac.in.\n"
            "I'm afraid I wasn't able to deliver your message to the following addresses.\n\n"
            "<ajiyvr@cse.iitb.ac.in>:\n"
            "550 5.1.1 <ajiyvr@cse.iitb.ac.in>: Recipient address rejected: User unknown in local recipient table\n"
        )
        self.assertTrue(
            is_bounce_email("MAILER-DAEMON@mailrly2.iitb.ac.in", "failure notice", raw_qmail_body)
        )
        extracted = extract_bounced_addresses(raw_qmail_body, {"ajiyvr@cse.iitb.ac.in", "other@mit.edu"})
        self.assertEqual(extracted, ["ajiyvr@cse.iitb.ac.in"])

        msg = EmailMessage()
        msg["From"] = "MAILER-DAEMON@mailrly2.iitb.ac.in"
        msg["Subject"] = "failure notice"
        msg.set_content(raw_qmail_body)

        tracker = InboundEmailTracker()
        res = tracker.process_message(msg)
        self.assertEqual(res.get("type"), "bounce")
        target.refresh_from_db()
        self.assertEqual(target.status, Client.Status.BOUNCED)
        self.assertIsNone(target.next_followup_due_at)
        self.assertFalse(target.is_followup_due)

    def test_email_validator_and_presend_bounce_blocking(self):
        """Test DNS/MX validation blocks invalid domains before SMTP and marks BOUNCED."""
        from outreach.mailer import dispatch_single_email
        from outreach.services.email_validator import validate_recipient_email

        ok_valid, msg_valid = validate_recipient_email("prof@iitb.ac.in")
        self.assertTrue(ok_valid, msg_valid)

        ok_bad_syntax, _ = validate_recipient_email("bad-email")
        self.assertFalse(ok_bad_syntax)

        ok_bad_mx, msg_bad_mx = validate_recipient_email("prof@nonexistent-fake-uni-xyz123.ac.in")
        self.assertFalse(ok_bad_mx)
        self.assertIn("MX", msg_bad_mx)

        bad_target = Client.objects.create(
            company_name="Fake Uni",
            contact_person="Prof. Fake",
            email="prof@nonexistent-fake-uni-xyz123.ac.in",
            status=Client.Status.DRAFT_GENERATED,
            draft_subject="Test",
            draft_body="Test body",
        )
        with patch("django.core.mail.EmailMultiAlternatives.send") as mock_send:
            result = dispatch_single_email(bad_target.pk)
            self.assertFalse(result["success"])
            mock_send.assert_not_called()

        bad_target.refresh_from_db()
        self.assertEqual(bad_target.status, Client.Status.BOUNCED)
        self.assertIn("MX", bad_target.bounce_reason)

    def test_markdown_to_clean_plaintext_and_zero_scrape_followup(self):
        """Test plain-text MIME conversion strips raw markdown and follow-ups omit university names."""
        from django.test.utils import override_settings
        from outreach.mailer import markdown_to_clean_plaintext
        from outreach.tasks import _static_followup_result

        sample_md = "If helpful, review my **background** and CV [here](https://drive.google.com/file/d/abc/view) and *projects*."
        clean = markdown_to_clean_plaintext(sample_md)
        self.assertEqual(
            clean,
            "If helpful, review my background and CV here (https://drive.google.com/file/d/abc/view) and projects.",
        )
        self.assertNotIn("[here](", clean)
        self.assertNotIn("**", clean)

        c = Client.objects.create(
            company_name="IIT BOMBAY",
            contact_person="Prof. Test User",
            email="test@iitb.ac.in",
            target_type=Client.TargetType.ACADEMIC,
            draft_subject="Research Inquiry",
        )
        sp = {"sender_name": "Test Sender", "sender_role": "Student", "mailbox_email": "sender@optima-example.org"}
        with override_settings(ALLOW_STATIC_EMAIL_FALLBACK=True):
            res = _static_followup_result(c, 1, sp)
            self.assertIn("IIT BOMBAY", res.body)
            plain_body = markdown_to_clean_plaintext(res.body)
            self.assertNotIn("[here](", plain_body)

    def test_self_sent_followup_never_triggers_replied_status(self):
        """Outbound follow-up email from user's own address in All Mail must never mark target REPLIED."""
        from datetime import timedelta
        from django.test.utils import override_settings
        from outreach.services.inbound_tracker import InboundEmailTracker

        target = Client.objects.create(
            company_name="IIT Roorkee",
            contact_person="Prof. Durga Toshniwal",
            email="durga.toshniwal@mfs.iitr.ac.in",
            status=Client.Status.FOLLOWUP_SENT,
            followup_stage=1,
            followup_count=1,
            last_message_id="<initial-123@optima-example.org>",
            last_contacted_at=timezone.now() - timedelta(days=1),
        )

        msg = EmailMessage()
        msg["From"] = "Test Sender <test.sender@optima-example.org>"
        msg["To"] = "durga.toshniwal@mfs.iitr.ac.in"
        msg["Subject"] = "Re: Research Internship Inquiry | Test Sender"
        msg["In-Reply-To"] = "<initial-123@optima-example.org>"
        msg["References"] = "<initial-123@optima-example.org>"
        msg["Message-ID"] = "<followup-456@optima-example.org>"
        msg.set_content("Dear Professor Toshniwal,\n\nI wanted to briefly follow up...")

        with override_settings(EMAIL_HOST_USER="test.sender@optima-example.org"):
            tracker = InboundEmailTracker()
            res = tracker.process_message(msg, user_email="test.sender@optima-example.org")
            self.assertEqual(res.get("type"), "ignored_self")

        target.refresh_from_db()
        self.assertEqual(target.status, Client.Status.FOLLOWUP_SENT)
        self.assertFalse(target.has_replied)
        self.assertIsNone(target.replied_at)

    def test_build_imap_search_criteria_and_lookback_api(self):
        """Test build_imap_search_criteria and lookback_days parameter on /api/sync-inbox/init/."""
        from datetime import timedelta
        from outreach.services.inbound_tracker import (
            InboundEmailTracker,
            build_imap_search_criteria,
        )

        expected_1d = (timezone.localdate() - timedelta(days=1)).strftime("%d-%b-%Y")
        self.assertEqual(build_imap_search_criteria(1), f'(SINCE "{expected_1d}")')
        self.assertEqual(build_imap_search_criteria(0), "ALL")
        self.assertEqual(build_imap_search_criteria(None), "ALL")

        with patch("outreach.services.inbound_tracker.init_inbound_sync") as mock_init:
            mock_init.return_value = {
                "status": "success",
                "success": True,
                "folder": '"[Gmail]/All Mail"',
                "lookback_days": 1,
                "imap_search": f'(SINCE "{expected_1d}")',
                "msg_nums": ["101", "102"],
                "total": 2,
            }
            resp = self.http_client.post(
                reverse("outreach:sync_inbox_init_api"),
                data=json.dumps({"lookback_days": 1}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 200)
            _, kwargs = mock_init.call_args
            self.assertEqual(kwargs.get("lookback_days"), 1)

        # Verify already-replied contact with existing EmailReply skips LLM sentiment call
        replied_c = Client.objects.create(
            company_name="IISc",
            contact_person="Prof. Already Replied",
            email="already@iisc.ac.in",
            status=Client.Status.REPLIED,
            has_replied=True,
            replied_at=timezone.now(),
            sentiment="Positive",
        )
        from outreach.models import EmailReply
        EmailReply.objects.create(
            client=replied_c,
            subject="Re: Inquiry",
            body="Sure, let us talk.",
            received_at=timezone.now(),
            sentiment="Positive",
            message_id="<existing-reply-999@iisc.ac.in>",
        )
        msg = EmailMessage()
        msg["From"] = "already@iisc.ac.in"
        msg["Subject"] = "Re: Inquiry"
        msg["Message-ID"] = "<existing-reply-999@iisc.ac.in>"
        msg.set_content("Sure, let us talk.")

        with patch("outreach.tasks._analyze_reply_sentiment") as mock_llm:
            tracker = InboundEmailTracker()
            res = tracker.process_message(msg)
            self.assertEqual(res.get("type"), "already_replied")
            mock_llm.assert_not_called()


class WarmLeadAndDynamicImapSyncTests(TestCase):
    """Tests for dynamic IMAP UID sync, batched warm-lead sentiment, work briefs, and AI priority ranking."""

    def setUp(self):
        self.http_client = TestClient()
        self.prof1 = Client.objects.create(
            company_name="MIT CSAIL",
            contact_person="Prof. Alice Vision",
            email="alice@csail.mit.edu",
            target_type=Client.TargetType.ACADEMIC,
            research_lab="Computer Vision Lab",
            industry="Computer Vision",
            status=Client.Status.INITIAL_SENT,
            last_message_id="<sent-alice@optima-example.org>",
        )
        self.prof2 = Client.objects.create(
            company_name="Stanford AI",
            contact_person="Prof. Bob NLP",
            email="bob@cs.stanford.edu",
            target_type=Client.TargetType.ACADEMIC,
            research_lab="NLP Group",
            industry="NLP",
            status=Client.Status.INITIAL_SENT,
            last_message_id="<sent-bob@optima-example.org>",
        )

    @patch("outreach.services.inbound_tracker._resolve_imap_credentials")
    @patch("outreach.services.inbound_tracker.imaplib.IMAP4_SSL")
    def test_init_inbound_sync_returns_exact_uid_count_beyond_150(self, mock_imap_cls, mock_creds):
        from outreach.services.inbound_tracker import init_inbound_sync

        mock_creds.return_value = ("sender@optima-example.org", "app-pass", "imap.gmail.com", 993)
        mock_mail = MagicMock()
        mock_imap_cls.return_value = mock_mail
        mock_mail.login.return_value = ("OK", [b"Logged in"])
        mock_mail.select.return_value = ("OK", [b"500"])
        uids_175 = " ".join(str(1000 + i) for i in range(175)).encode("utf-8")
        mock_mail.uid.return_value = ("OK", [uids_175])

        res = init_inbound_sync(lookback_days=30)
        self.assertTrue(res["success"])
        self.assertEqual(res["total"], 175)
        self.assertEqual(len(res["uids"]), 175)
        self.assertEqual(res["uids"][0], "1174")
        self.assertEqual(res["window_label"], "Last 30 days")

        # Zero messages case
        mock_mail.uid.return_value = ("OK", [b""])
        res_zero = init_inbound_sync(lookback_days=1)
        self.assertTrue(res_zero["success"])
        self.assertEqual(res_zero["total"], 0)
        self.assertEqual(res_zero["uids"], [])
        self.assertEqual(res_zero["window_label"], "Last 24 hrs")

    @patch("outreach.tasks._new_gemini_client")
    @patch("outreach.services.inbound_tracker._resolve_imap_credentials")
    @patch("outreach.services.inbound_tracker.imaplib.IMAP4_SSL")
    def test_chunk_prefilters_self_and_unrelated_and_routes_model_tiers(
        self, mock_imap_cls, mock_creds, mock_gemini_client
    ):
        from django.conf import settings
        from outreach.services.inbound_tracker import sync_inbound_emails_chunk

        mock_creds.return_value = ("sender@optima-example.org", "app-pass", "imap.gmail.com", 993)
        mock_mail = MagicMock()
        mock_imap_cls.return_value = mock_mail
        mock_mail.login.return_value = ("OK", [b"Logged in"])
        mock_mail.select.return_value = ("OK", [b"3"])

        hdr_self = b"From: sender@optima-example.org\r\nSubject: Sent copy\r\nMessage-ID: <m1@optima-example.org>\r\n\r\n"
        hdr_unrelated = b"From: newsletter@random.com\r\nSubject: Weekly Digest\r\nMessage-ID: <m2@random>\r\n\r\n"
        hdr_prof1 = (
            b"From: alice@csail.mit.edu\r\n"
            b"Subject: Re: Research Internship\r\n"
            b"In-Reply-To: <sent-alice@optima-example.org>\r\n"
            b"Message-ID: <reply-alice@csail.mit.edu>\r\n\r\n"
        )
        raw_prof1 = (
            b"From: alice@csail.mit.edu\r\n"
            b"Subject: Re: Research Internship\r\n"
            b"In-Reply-To: <sent-alice@optima-example.org>\r\n"
            b"Message-ID: <reply-alice@csail.mit.edu>\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
            b"Hi Test, your CV looks great! Let us schedule a quick Zoom call next week."
        )

        def uid_side_effect(cmd, arg1, arg2):
            if cmd == "FETCH" and "HEADER.FIELDS" in arg2:
                return (
                    "OK",
                    [
                        (b"1 (UID 201 BODY[HEADER.FIELDS ...])", hdr_self),
                        (b"2 (UID 202 BODY[HEADER.FIELDS ...])", hdr_unrelated),
                        (b"3 (UID 203 BODY[HEADER.FIELDS ...])", hdr_prof1),
                    ],
                )
            if cmd == "FETCH" and arg1 == "203" and arg2 == "(RFC822)":
                return ("OK", [(b"3 (UID 203 RFC822)", raw_prof1)])
            raise AssertionError(f"Unexpected UID FETCH for {arg1} {arg2}")

        mock_mail.uid.side_effect = uid_side_effect

        mock_ai = MagicMock()
        mock_gemini_client.return_value = mock_ai

        lite_resp = MagicMock()
        lite_resp.text = json.dumps(
            [
                {
                    "target_id": self.prof1.pk,
                    "is_warm_lead": True,
                    "sentiment": "Interested",
                    "reply_summary": "Invited candidate for a Zoom call next week.",
                }
            ]
        )
        medium_resp = MagicMock()
        medium_resp.text = "- Core area: 3D Computer Vision & neural rendering.\n- Intern work: PyTorch training & evaluation."
        mock_ai.models.generate_content.side_effect = [lite_resp, medium_resp]

        res = sync_inbound_emails_chunk(msg_nums=["201", "202", "203"])
        self.assertTrue(res["success"])
        self.assertEqual(res["checked"], 3)
        self.assertEqual(res["skipped_unrelated"], 2)
        self.assertEqual(res["replies"], 1)
        self.assertEqual(res["warm_leads"], 1)

        # Verify model routing: call 1 = GEMINI_LITE_MODEL, call 2 = GEMINI_MEDIUM_MODEL
        calls = mock_ai.models.generate_content.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].kwargs["model"], settings.GEMINI_LITE_MODEL)
        self.assertEqual(calls[1].kwargs["model"], settings.GEMINI_MEDIUM_MODEL)

        self.prof1.refresh_from_db()
        self.assertEqual(self.prof1.status, Client.Status.REPLIED)
        self.assertTrue(self.prof1.is_warm_lead)
        self.assertEqual(self.prof1.reply_sentiment, "Interested")
        self.assertIn("Zoom call", self.prof1.reply_snippet)
        self.assertIn("3D Computer Vision", self.prof1.professor_work_brief)

    @patch("outreach.tasks._new_gemini_client")
    def test_rank_warm_leads_priority_endpoint_uses_frontier_model_and_sorts_dashboard(
        self, mock_gemini_client
    ):
        from django.conf import settings

        self.prof1.status = Client.Status.REPLIED
        self.prof1.has_replied = True
        self.prof1.is_warm_lead = True
        self.prof1.reply_sentiment = "Interested"
        self.prof1.reply_snippet = "Let us schedule an interview."
        self.prof1.professor_work_brief = "- 3D Vision & NeRFs."
        self.prof1.save()

        self.prof2.status = Client.Status.REPLIED
        self.prof2.has_replied = True
        self.prof2.is_warm_lead = True
        self.prof2.reply_sentiment = "Positive"
        self.prof2.reply_snippet = "Reach out next month."
        self.prof2.professor_work_brief = "- LLM reasoning."
        self.prof2.save()

        prof3_rejected = Client.objects.create(
            company_name="Declined Univ",
            contact_person="Prof. Declined",
            email="declined@univ.edu",
            status=Client.Status.REPLIED,
            has_replied=True,
            is_warm_lead=False,
            reply_sentiment="Not Interested",
            reply_snippet="I am not working on statistical learning theory.",
            priority_rank=99,
        )

        mock_ai = MagicMock()
        mock_gemini_client.return_value = mock_ai
        frontier_resp = MagicMock()
        frontier_resp.text = json.dumps(
            [
                {"target_id": self.prof2.pk, "rank": 1, "reason": "Direct LLM reasoning match."},
                {"target_id": self.prof1.pk, "rank": 2, "reason": "Strong CV fit."},
            ]
        )
        mock_ai.models.generate_content.return_value = frontier_resp

        resp = self.http_client.post(
            reverse("outreach:rank_warm_leads_priority_api"),
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["ranked_count"], 2)
        self.assertEqual(
            mock_ai.models.generate_content.call_args.kwargs["model"],
            settings.GEMINI_FRONTIER_MODEL,
        )
        # Verify Not Interested professor was NOT sent to frontier model & stale rank cleared
        prompt_sent = mock_ai.models.generate_content.call_args.kwargs["contents"]
        self.assertNotIn("Prof. Declined", prompt_sent)
        prof3_rejected.refresh_from_db()
        self.assertIsNone(prof3_rejected.priority_rank)

        self.prof1.refresh_from_db()
        self.prof2.refresh_from_db()
        self.assertEqual(self.prof2.priority_rank, 1)
        self.assertEqual(self.prof1.priority_rank, 2)

        dash_resp = self.http_client.get(reverse("outreach:dashboard") + "?status=Replied")
        self.assertEqual(dash_resp.status_code, 200)
        html = dash_resp.content.decode("utf-8")
        self.assertIn("Warm Sponsors (2)", html)
        self.assertIn("Rescan Inbox for Warm Leads", html)
        self.assertIn("Rank Warm Leads by Priority (AI)", html)
        self.assertIn("#1", html)
        self.assertIn("Direct LLM reasoning match.", html)
        # Verify redundant dropdown options were removed
        self.assertNotIn('value="Pinged"', html)
        self.assertNotIn('value="Follow Up"', html)
        self.assertNotIn('value="Rejected"', html)

    def test_interested_leads_page_meetings_and_outcome_toggle_and_archive(self):
        from datetime import timedelta

        self.prof1.status = Client.Status.REPLIED
        self.prof1.has_replied = True
        self.prof1.is_warm_lead = True
        self.prof1.reply_sentiment = "Interested"
        self.prof1.reply_snippet = "Let us talk."
        self.prof1.save()

        self.prof2.status = Client.Status.MEETING_SET
        self.prof2.has_replied = True
        self.prof2.is_warm_lead = True
        self.prof2.reply_sentiment = "Interested"
        self.prof2.meeting_at = timezone.now() - timedelta(days=1)
        self.prof2.meeting_notes = "Zoom call done"
        self.prof2.save()

        declined = Client.objects.create(
            company_name="No Openings Univ",
            contact_person="Prof. No Openings",
            email="no@univ.edu",
            status=Client.Status.REPLIED,
            has_replied=True,
            is_warm_lead=False,
            reply_sentiment="Not Interested",
        )

        archived = Client.objects.create(
            company_name="Archived Univ",
            contact_person="Prof. Archived",
            email="arch@univ.edu",
            status=Client.Status.ARCHIVED,
            followup_stage=Client.FollowupStage.COMPLETED,
            followup_count=3,
        )

        # Dedicated /interested-leads/ page excludes Not Interested and Archived, shows Warm Sponsors UI & past meeting
        resp = self.http_client.get(reverse("outreach:interested_leads"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("Warm Sponsors", html)
        self.assertIn("Sponsor Synergy &amp; Pitch Brief", html)
        self.assertIn("Prof. Alice Vision", html)
        self.assertIn("Prof. Bob NLP", html)
        self.assertIn("Zoom call done", html)
        self.assertNotIn("Prof. No Openings", html)
        self.assertNotIn("Prof. Archived", html)

        # Manual toggle outcome to Not Interested removes from warm_leads_count
        toggle_resp = self.http_client.post(
            reverse("outreach:update_target_outcome_api", args=[self.prof1.pk]),
            data=json.dumps({"outcome": "Not Interested"}),
            content_type="application/json",
        )
        self.assertEqual(toggle_resp.status_code, 200)
        self.assertEqual(toggle_resp.json()["warm_leads_count"], 1)

        # Archived target is excluded from default dashboard and visible under ?status=Archived
        default_dash = self.http_client.get(reverse("outreach:dashboard"))
        self.assertNotIn("Prof. Archived", default_dash.content.decode("utf-8"))
        arch_dash = self.http_client.get(reverse("outreach:dashboard") + "?status=Archived")
        self.assertIn("Prof. Archived", arch_dash.content.decode("utf-8"))
