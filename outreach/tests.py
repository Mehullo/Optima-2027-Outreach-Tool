import io
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.test.utils import override_settings
from django.urls import reverse
from django.utils import timezone

from .models import ActionLog, Client, LinkedInReachout
from .tasks import (
    _convert_markdown_body_to_html,
    _send_single_email,
    get_local_mailbox,
    parse_contact_name_and_salutation,
    send_followups,
)
from .views import _parse_contact_file


class LinkedInReachoutFlowTests(TestCase):
    def setUp(self):
        self.client_record = Client.objects.create(
            company_name="Acme Corp",
            contact_person="Alice Founder",
            email="alice@acme.test",
            industry="Consulting",
        )

    def test_can_log_manual_linkedin_reachout_without_login(self):
        response = self.client.post(
            reverse("outreach:log_linkedin_reachout", args=[self.client_record.pk]),
            {
                "reachout_type": LinkedInReachout.ReachoutType.DIRECT_MESSAGE,
                "happened_at": "2026-03-15T11:30",
                "notes": "Sent initial intro over LinkedIn.",
            },
        )

        self.assertRedirects(
            response,
            reverse("outreach:log_linkedin_reachout", args=[self.client_record.pk]),
        )
        reachout = LinkedInReachout.objects.get()
        self.assertEqual(reachout.client, self.client_record)
        self.assertIsNone(reachout.team_member)
        self.assertEqual(
            reachout.reachout_type, LinkedInReachout.ReachoutType.DIRECT_MESSAGE
        )
        self.assertEqual(reachout.notes, "Sent initial intro over LinkedIn.")


class SingleUserZeroLoginAccessTests(TestCase):
    def test_all_primary_pages_load_without_user_profile_or_login(self):
        url_names = [
            "outreach:dashboard",
            "outreach:prompt_studio",
            "outreach:profile_manager",
            "outreach:followup_queue",
            "outreach:mailbox_settings",
            "outreach:campaign_list",
            "outreach:add_contact",
            "outreach:import_contacts",
            "outreach:scan_replies",
        ]
        for url_name in url_names:
            with self.subTest(url_name=url_name):
                response = self.client.get(reverse(url_name))
                self.assertEqual(response.status_code, 200)


class DashboardCompanyFilterTests(TestCase):
    def setUp(self):
        self.acme_primary = Client.objects.create(
            company_name="Acme Corp",
            contact_person="Alice One",
            email="alice.one@acme.test",
            industry="Consulting",
        )
        self.acme_secondary = Client.objects.create(
            company_name="Acme Corp",
            contact_person="Alice Two",
            email="alice.two@acme.test",
            industry="Consulting",
        )
        self.other_client = Client.objects.create(
            company_name="Beta Labs",
            contact_person="Bob Other",
            email="bob@beta.test",
            industry="SaaS",
        )

    def test_dashboard_can_filter_clients_by_company_name(self):
        response = self.client.get(reverse("outreach:dashboard"), {"company": "Acme"})

        self.assertEqual(response.status_code, 200)
        companies = {client.company_name for client in response.context["clients"]}
        contacts = {client.contact_person for client in response.context["clients"]}
        self.assertEqual(companies, {"Acme Corp"})
        self.assertEqual(contacts, {"Alice One", "Alice Two"})
        self.assertEqual(response.context["company_filter"], "Acme")
        self.assertIn("Acme Corp", response.context["company_choices"])
        self.assertIn("Beta Labs", response.context["company_choices"])


class LocalMailboxSettingsTests(TestCase):
    @override_settings(EMAIL_HOST_USER="", EMAIL_HOST_PASSWORD="")
    def test_run_campaign_requires_mailbox_setup_when_unconfigured(self):
        response = self.client.post(reverse("outreach:run_campaign"), {})
        self.assertRedirects(response, reverse("outreach:mailbox_settings"))


class PersonalizedFollowupTests(TestCase):
    def setUp(self):
        self.mailbox = get_local_mailbox()
        self.mailbox.sender_name = "Asha Rao"
        self.mailbox.sender_role = "Outreach Lead"
        self.mailbox.mailbox_email = "asha.mail@test.com"
        self.mailbox.mailbox_app_password = "app-pass-123"
        self.mailbox.save()

        self.client_one = Client.objects.create(
            company_name="Own Client",
            contact_person="Client One",
            email="own@test.com",
            industry="Consulting",
            status=Client.Status.PINGED,
            last_contacted_at=timezone.now() - timedelta(days=10),
        )
        self.client_two = Client.objects.create(
            company_name="Second Client",
            contact_person="Client Two",
            email="second@test.com",
            industry="SaaS",
            status=Client.Status.PINGED,
            last_contacted_at=timezone.now() - timedelta(days=10),
        )

    @patch("outreach.tasks._send_single_email")
    @override_settings(
        GOOGLE_CLOUD_PROJECT="", ALLOW_STATIC_EMAIL_FALLBACK=True
    )
    def test_followups_use_local_mailbox_and_send_to_all_due_contacts(self, mock_send):
        captured = []

        def _fake_send(**kwargs):
            captured.append(kwargs)
            return True, "Sent"

        mock_send.side_effect = _fake_send

        result = send_followups()

        self.client_one.refresh_from_db()
        self.client_two.refresh_from_db()

        self.assertEqual(result["sent"], 2)
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0]["sender_profile"]["sender_name"], "Asha Rao")
        self.assertEqual(captured[0]["sender_profile"]["mailbox_email"], "asha.mail@test.com")
        self.assertIn(self.client_one.status, [Client.Status.FOLLOWUP_SENT, Client.Status.FOLLOW_UP])
        self.assertIn(self.client_two.status, [Client.Status.FOLLOWUP_SENT, Client.Status.FOLLOW_UP])
        self.assertEqual(ActionLog.objects.count(), 2)


class EmailSignatureAndMimeTests(TestCase):
    @patch("smtplib.SMTP")
    def test_send_single_email_assembles_cid_logo_and_two_column_signature(self, mock_smtp):
        mock_server = MagicMock()
        mock_smtp.return_value.__enter__.return_value = mock_server

        sender_profile = {
            "mailbox_email": "test@example.com",
            "mailbox_password": "secretpassword",
            "smtp_host": "smtp.example.com",
            "smtp_port": 587,
            "from_header": "Test Sender <test@example.com>",
            "sender_name": "Test Sender",
        }

        success, message = _send_single_email(
            recipient_email="prof@university.edu",
            subject="Research Internship Inquiry",
            body="Dear Professor,\n\nI admire your research on autonomous systems.",
            cc_emails=[],
            sender_profile=sender_profile,
            attach_cv=False,
        )

        self.assertTrue(success, f"Send failed: {message}")
        mock_server.send_message.assert_called_once()
        sent_msg = mock_server.send_message.call_args[0][0]

        # Verify MIME structure
        self.assertEqual(sent_msg.get_content_type(), "multipart/related")
        subparts = sent_msg.get_payload()

        # First subpart is multipart/alternative (plain + html)
        alt_part = subparts[0]
        self.assertEqual(alt_part.get_content_type(), "multipart/alternative")
        plain_part, html_part = alt_part.get_payload()

        self.assertEqual(plain_part.get_content_type(), "text/plain")
        self.assertEqual(html_part.get_content_type(), "text/html")

        plain_text = plain_part.get_payload(decode=True).decode("utf-8")
        html_text = html_part.get_payload(decode=True).decode("utf-8")

        # Verify signature details in plain text fallback
        self.assertIn("Test Sender", plain_text)
        self.assertIn("Indian Institute of Technology, Kharagpur", plain_text)
        self.assertIn("test.sender@optima-example.org", plain_text)
        self.assertIn("+91 9000000000", plain_text)

        # Verify HTML table structure and CID image reference
        self.assertIn('src="cid:iitkgp_logo"', html_text)
        self.assertIn("border-right: 1.5px solid #1e3a8a", html_text)
        self.assertIn("Test Sender", html_text)
        self.assertIn("test.sender@optima-example.org", html_text)

        # Second subpart of related is the inline image
        self.assertEqual(len(subparts), 2)
        image_part = subparts[1]
        self.assertEqual(image_part.get_content_type(), "image/png")
        self.assertEqual(image_part["Content-ID"], "<iitkgp_logo>")
        self.assertIn("inline", image_part["Content-Disposition"])

    @patch("smtplib.SMTP")
    def test_send_single_email_converts_markdown_links_to_clickable_html_anchors(self, mock_smtp):
        mock_server = MagicMock()
        mock_smtp.return_value.__enter__.return_value = mock_server

        sender_profile = {
            "mailbox_email": "test@example.com",
            "mailbox_password": "secretpassword",
            "smtp_host": "smtp.example.com",
            "smtp_port": 587,
            "from_header": "Test Sender <test@example.com>",
            "sender_name": "Test Sender",
        }

        body_with_links = (
            "Dear Professor Banerjee,\n\n"
            "I have summarized my background and technical projects in my [CV](https://drive.google.com/file/d/sample123/view) "
            "and detailed reports [here](https://drive.google.com/folder/reports).\n\n"
            "Yours Sincerely,"
        )

        success, _ = _send_single_email(
            recipient_email="banerjee@iitkgp.ac.in",
            subject="Research Internship Inquiry",
            body=body_with_links,
            cc_emails=[],
            sender_profile=sender_profile,
            attach_cv=False,
        )

        self.assertTrue(success)
        sent_msg = mock_server.send_message.call_args[0][0]
        alt_part = sent_msg.get_payload()[0]
        html_part = alt_part.get_payload()[1]
        html_text = html_part.get_payload(decode=True).decode("utf-8")

        # Must contain actual <a href="..."> tags with target="_blank"
        self.assertIn('<a href="https://drive.google.com/file/d/sample123/view" target="_blank"', html_text)
        self.assertIn('>CV</a>', html_text)
        self.assertIn('<a href="https://drive.google.com/folder/reports" target="_blank"', html_text)
        self.assertIn('>here</a>', html_text)


class SalutationAndNameParsingTests(TestCase):
    def test_academic_professor_with_honorific(self):
        info = parse_contact_name_and_salutation("Prof. Percy Liang", target_type="Academic")
        self.assertEqual(info["first_name"], "Percy")
        self.assertEqual(info["last_name"], "Liang")
        self.assertEqual(info["recipient_name"], "Liang")
        self.assertEqual(info["salutation_greeting"], "Dear Professor Liang,")

    def test_academic_doctor_with_full_name(self):
        info = parse_contact_name_and_salutation("Dr. Devarati Mukherjee", target_type="Academic")
        self.assertEqual(info["first_name"], "Devarati")
        self.assertEqual(info["last_name"], "Mukherjee")
        self.assertEqual(info["recipient_name"], "Mukherjee")
        self.assertEqual(info["salutation_greeting"], "Dear Professor Mukherjee,")

    def test_academic_single_name(self):
        info = parse_contact_name_and_salutation("Devarati", target_type="Academic")
        self.assertEqual(info["first_name"], "Devarati")
        self.assertEqual(info["last_name"], "Devarati")
        self.assertEqual(info["recipient_name"], "Devarati")
        self.assertEqual(info["salutation_greeting"], "Dear Professor Devarati,")

    def test_industry_startup_founder(self):
        info = parse_contact_name_and_salutation("Alex Wang", target_type="Industry")
        self.assertEqual(info["first_name"], "Alex")
        self.assertEqual(info["last_name"], "Wang")
        self.assertEqual(info["recipient_name"], "Alex")
        self.assertEqual(info["salutation_greeting"], "Hi Alex,")

    def test_blank_name_guardrail_academic(self):
        info = parse_contact_name_and_salutation("", target_type="Academic", company="Stanford University")
        self.assertEqual(info["salutation_greeting"], "Dear Research Team at Stanford University,")
        self.assertNotIn("Hello Prof.,", info["salutation_greeting"])
        self.assertNotIn("Dear ,", info["salutation_greeting"])

    def test_blank_name_guardrail_industry(self):
        info = parse_contact_name_and_salutation("", target_type="Industry", company="Scale AI")
        self.assertEqual(info["salutation_greeting"], "Hi Scale AI Team,")
        self.assertNotIn("Hello Prof.,", info["salutation_greeting"])
        self.assertNotIn("Dear ,", info["salutation_greeting"])


class FlexibleContactImporterTests(TestCase):
    def test_manual_csv_with_aliases(self):
        csv_content = (
            "Full Name,Email,Department,University,Comments\n"
            'Dr. Devarati Mukherjee,devarati@cse.iitkgp.ac.in,Computer Science,IIT Kharagpur,"Stochastic optimization and multi-agent coordination"\n'
            'Prof. Percy Liang,pliang@cs.stanford.edu,Computer Science,Stanford University,"Foundation models and benchmark evaluation"\n'
        )
        file_obj = io.BytesIO(csv_content.encode("utf-8"))
        file_obj.name = "professors.csv"

        rows, errors = _parse_contact_file(file_obj, skip_unverified=False, default_target_type="Academic")
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(rows), 2)

        first_row = rows[0]
        self.assertEqual(first_row["contact_person"], "Devarati Mukherjee")
        self.assertEqual(first_row["email"], "devarati@cse.iitkgp.ac.in")
        self.assertEqual(first_row["company_name"], "IIT Kharagpur")
        self.assertEqual(first_row["industry"], "Computer Science")
        self.assertEqual(first_row["recent_papers_or_products"], "Stochastic optimization and multi-agent coordination")
        self.assertEqual(first_row["title"], "Professor")
        self.assertEqual(first_row["target_type"], Client.TargetType.ACADEMIC)

        second_row = rows[1]
        self.assertEqual(second_row["contact_person"], "Percy Liang")
        self.assertEqual(second_row["company_name"], "Stanford University")

    def test_missing_email_header_fails_gracefully(self):
        csv_content = (
            "Full Name,Department,University\n"
            "Dr. Devarati Mukherjee,Computer Science,IIT Kharagpur\n"
        )
        file_obj = io.BytesIO(csv_content.encode("utf-8"))
        file_obj.name = "invalid.csv"

        rows, errors = _parse_contact_file(file_obj, skip_unverified=False)
        self.assertEqual(len(rows), 0)
        self.assertTrue(any("Missing required Email column" in err for err in errors))

    def test_minimal_csv_only_email(self):
        csv_content = "Email\nalice.smith@berkeley.edu\n"
        file_obj = io.BytesIO(csv_content.encode("utf-8"))
        file_obj.name = "minimal.csv"

        rows, errors = _parse_contact_file(file_obj, skip_unverified=False, default_target_type="Academic")
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["email"], "alice.smith@berkeley.edu")
        self.assertEqual(row["contact_person"], "Alice Smith")
        self.assertEqual(row["company_name"], "Academic Institution")
        self.assertEqual(row["industry"], "Academic Research")
        self.assertEqual(row["title"], "Professor")

    def test_case_insensitive_and_punctuation_normalization(self):
        csv_content = (
            "E-MAIL,full_name,institution_name,research-focus,Role\n"
            'satya@microsoft.com,Satya Nadella,Microsoft,"Distributed systems and Cloud",CEO\n'
        )
        file_obj = io.BytesIO(csv_content.encode("utf-8"))
        file_obj.name = "custom.csv"

        rows, errors = _parse_contact_file(file_obj, skip_unverified=False, default_target_type="Industry")
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["email"], "satya@microsoft.com")
        self.assertEqual(row["contact_person"], "Satya Nadella")
        self.assertEqual(row["company_name"], "Microsoft")
        self.assertEqual(row["recent_papers_or_products"], "Distributed systems and Cloud")
        self.assertEqual(row["title"], "CEO")
        self.assertEqual(row["target_type"], Client.TargetType.INDUSTRY)

    def test_import_contacts_view_creates_clients(self):
        with open("test_manual_professors.csv", "rb") as f:
            uploaded = SimpleUploadedFile(
                "test_manual_professors.csv",
                f.read(),
                content_type="text/csv",
            )
        response = self.client.post(
            reverse("outreach:import_contacts"),
            {
                "csv_file": uploaded,
                "target_type": Client.TargetType.ACADEMIC,
                "skip_unverified": False,
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)

        devarati = Client.objects.get(email="devarati@cse.iitkgp.ac.in")
        self.assertEqual(devarati.contact_person, "Devarati Mukherjee")
        self.assertEqual(devarati.company_name, "IIT Kharagpur")
        self.assertEqual(devarati.industry, "Computer Science")
        self.assertEqual(devarati.title, "Professor")
        self.assertIn("Stochastic optimization", devarati.recent_papers_or_products)
        self.assertEqual(devarati.status, Client.Status.NOT_CONTACTED)

    def test_split_first_and_last_name_aliases(self):
        csv_content = (
            "First,Last,Mail,School,Field\n"
            "Geoffrey,Hinton,geoff@vector.ai,University of Toronto,Deep Learning\n"
        )
        file_obj = io.BytesIO(csv_content.encode("utf-8"))
        file_obj.name = "split_names.csv"

        rows, errors = _parse_contact_file(file_obj, skip_unverified=False)
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["contact_person"], "Geoffrey Hinton")
        self.assertEqual(rows[0]["email"], "geoff@vector.ai")
        self.assertEqual(rows[0]["company_name"], "University of Toronto")
        self.assertEqual(rows[0]["industry"], "Deep Learning")

    def test_excel_file_import(self):
        import pandas as pd
        df = pd.DataFrame([
            {
                "Full Name": "Prof. Yann LeCun",
                "Contact Email": "yann@nyu.edu",
                "University": "New York University",
                "Department": "Data Science",
                "Research Focus": "Energy-based models and self-supervised learning",
            }
        ])
        buffer = io.BytesIO()
        df.to_excel(buffer, index=False)
        buffer.seek(0)
        buffer.name = "professors.xlsx"

        rows, errors = _parse_contact_file(buffer, skip_unverified=False)
        self.assertEqual(len(errors), 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["contact_person"], "Yann LeCun")
        self.assertEqual(rows[0]["email"], "yann@nyu.edu")
        self.assertEqual(rows[0]["company_name"], "New York University")
        self.assertEqual(rows[0]["recent_papers_or_products"], "Energy-based models and self-supervised learning")

    def test_skip_unverified_filter(self):
        csv_content = (
            "Email,Name,Email Status\n"
            "v1@mit.edu,Verified Contact,verified\n"
            "u1@mit.edu,Unverified Contact,unverified\n"
        )
        file_obj = io.BytesIO(csv_content.encode("utf-8"))
        file_obj.name = "status_check.csv"

        rows, errors = _parse_contact_file(file_obj, skip_unverified=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["email"], "v1@mit.edu")
        self.assertEqual(len(errors), 1)
        self.assertIn("u1@mit.edu", errors[0])


