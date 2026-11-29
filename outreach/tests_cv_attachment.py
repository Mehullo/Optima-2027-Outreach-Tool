import io
import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.test.utils import override_settings
from django.urls import reverse

from .context_engine import resolve_cv_attachment_path, resolve_cv_delivery_mode
from .models import Client
from .tasks import (
    _initial_email_prompt,
    _send_single_email,
    _static_followup_result,
)


@override_settings(
    EMAIL_HOST_USER="test.sender@optima-example.org",
    EMAIL_HOST_PASSWORD="mock-app-password",
    ALLOW_STATIC_EMAIL_FALLBACK=True,
)
class CVAttachmentAndDeliveryTests(TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.profile_path = Path(self.tmp_dir.name) / "candidate_profile.json"
        self.pdf_path = Path(self.tmp_dir.name) / "candidate_cv.pdf"

        # Create dummy PDF bytes
        self.dummy_pdf_bytes = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF"
        self.pdf_path.write_bytes(self.dummy_pdf_bytes)

        self.sample_profile = {
            "candidate_name": "Test Sender",
            "candidate_title": "Undergraduate Student / Researcher",
            "core_bio": "B.Tech in Industrial and Systems Engineering at IIT Kharagpur.",
            "cv_drive_url": "https://drive.google.com/file/d/1CvDriveTestLink/view",
            "linkedin_url": "https://www.linkedin.com/in/example-sender/",
            "cv_delivery_mode": "attachment",
            "cv_attachment_path": str(self.pdf_path),
            "snippets": [],
        }
        with open(self.profile_path, "w", encoding="utf-8") as fh:
            json.dump(self.sample_profile, fh)

        self.client_recipient = Client.objects.create(
            company_name="Stanford Artificial Intelligence Laboratory",
            contact_person="Prof. Percy Liang",
            email="pliang@cs.stanford.test",
            target_type=Client.TargetType.ACADEMIC,
            industry="Natural Language Processing",
        )

        self.sender_profile = {
            "mailbox_email": "test.sender@optima-example.org",
            "mailbox_password": "mock-app-password",
            "sender_name": "Test Sender",
            "sender_role": "Undergraduate Researcher",
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "from_header": "Test Sender <test.sender@optima-example.org>",
        }

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_resolve_cv_delivery_mode(self):
        # Automated delivery rules: Stage 0 = attachment; Stages 1, 2, 3 = link
        self.assertEqual(resolve_cv_delivery_mode(stage=0), "attachment")
        self.assertEqual(resolve_cv_delivery_mode(stage=1), "link")
        self.assertEqual(resolve_cv_delivery_mode(stage=2), "link")
        self.assertEqual(resolve_cv_delivery_mode(stage=3), "link")

    def test_resolve_cv_attachment_path(self):
        path = resolve_cv_attachment_path({"cv_attachment_path": str(self.pdf_path)})
        self.assertIsNotNone(path)
        self.assertTrue(path.exists())

    @patch("smtplib.SMTP")
    def test_send_single_email_with_pdf_attachment(self, mock_smtp_cls):
        mock_server = MagicMock()
        mock_smtp_cls.return_value.__enter__.return_value = mock_server

        with override_settings(CANDIDATE_PROFILE_PATH=str(self.profile_path)):
            success, message = _send_single_email(
                recipient_email=self.client_recipient.email,
                subject="Test Attachment Subject",
                body="Hello Professor Liang,\n\nPlease find my CV [here](https://drive.google.com/test) and attached.",
                cc_emails=[],
                sender_profile=self.sender_profile,
                stage=0,
                attach_cv=True,
            )

        self.assertTrue(success, f"Email sending failed: {message}")
        mock_server.send_message.assert_called_once()
        msg_sent = mock_server.send_message.call_args[0][0]

        # In Stage 0 attachment mode: outer must be multipart/mixed
        self.assertEqual(msg_sent.get_content_type(), "multipart/mixed")
        payload = msg_sent.get_payload()

        # Check for application/pdf part
        content_types = [part.get_content_type() for part in payload]
        self.assertIn("application/pdf", content_types)
        self.assertIn("multipart/related", content_types)

        pdf_part = next(part for part in payload if part.get_content_type() == "application/pdf")
        disposition = pdf_part.get("Content-Disposition", "")
        self.assertIn("attachment", disposition)
        self.assertIn("Test_Brochure.pdf", disposition)

    @patch("smtplib.SMTP")
    def test_send_single_email_link_mode_no_attachment(self, mock_smtp_cls):
        mock_server = MagicMock()
        mock_smtp_cls.return_value.__enter__.return_value = mock_server

        with override_settings(CANDIDATE_PROFILE_PATH=str(self.profile_path)):
            success, message = _send_single_email(
                recipient_email=self.client_recipient.email,
                subject="Test Link Subject",
                body="Hello Professor Liang,\n\nPlease view my CV [here](https://drive.google.com/test).",
                cc_emails=[],
                sender_profile=self.sender_profile,
                stage=1,
                attach_cv=False,
            )

        self.assertTrue(success, f"Email sending failed: {message}")
        mock_server.send_message.assert_called_once()
        msg_sent = mock_server.send_message.call_args[0][0]

        # Follow-up stage bypasses PDF attachment: outer is multipart/related
        self.assertEqual(msg_sent.get_content_type(), "multipart/related")
        payload = msg_sent.get_payload()
        content_types = [part.get_content_type() for part in payload]
        self.assertNotIn("application/pdf", content_types)

    def test_initial_email_prompt_branches_by_cv_mode(self):
        with override_settings(CANDIDATE_PROFILE_PATH=str(self.profile_path)):
            prompt, _ = _initial_email_prompt(
                self.client_recipient,
                self.sender_profile,
                None,
            )
            # Initial prompt must reference PDF attachment and forbid Stage 0 hyperlinks
            self.assertIn("attached to this email as a PDF document", prompt)
            self.assertIn("Test_Brochure.pdf", prompt)
            self.assertIn("Do NOT include any hyperlinks", prompt)

    def test_followup_email_static_attachment_mode(self):
        with override_settings(CANDIDATE_PROFILE_PATH=str(self.profile_path)):
            result = _static_followup_result(
                self.client_recipient,
                followup_number=1,
                sender_profile=self.sender_profile,
            )
            self.assertTrue(result.can_send)
            # Follow-ups must contain Drive link and not claim attachment
            self.assertIn("drive.google.com", result.body)
            self.assertNotIn("in my attached CV", result.body)

    def test_profile_manager_get_view(self):
        with patch("outreach.views.DEFAULT_PROFILE_PATH", self.profile_path):
            response = self.client.get(reverse("outreach:profile_manager"))
            self.assertEqual(response.status_code, 200)
            # Toggle UI must be completely removed
            self.assertNotContains(response, 'name="cv_delivery_mode"')
            self.assertNotContains(response, 'id="mode_attachment"')
            self.assertNotContains(response, 'id="mode_link"')
            # File pickers MUST be completely eliminated: zero <input type="file">
            self.assertNotContains(response, '<input type="file"')
            # Automated delivery indicators and Refresh CV Cache button must be present
            self.assertContains(response, "Candidate CV Document")
            self.assertContains(response, "Automated Google Drive Sync Active")
            self.assertContains(response, "Refresh CV Cache")
            self.assertContains(response, "Google Drive Cached PDF:")

    def test_profile_manager_post_save_delivery_mode(self):
        with patch("outreach.views.DEFAULT_PROFILE_PATH", self.profile_path):
            response = self.client.post(
                reverse("outreach:profile_manager"),
                {
                    "action": "save_profile",
                    "candidate_name": "Test Sender",
                    "candidate_title": "Undergraduate",
                    "core_bio": "Updated core bio text here.",
                    "cv_drive_url": "https://drive.google.com/test",
                    "linkedin_url": "https://www.linkedin.com/in/example-sender/",
                },
            )
            self.assertRedirects(response, reverse("outreach:profile_manager"))

            from outreach.models import CandidateProfile
            active = CandidateProfile.get_active_profile()
            self.assertEqual(active.candidate_name, "Test Sender")
            self.assertIn("Updated core bio", active.core_bio)

    def test_profile_manager_refresh_cv_cache(self):
        from outreach.utils.cv_loader import DEFAULT_CACHE_PATH

        test_cache_target = Path(self.tmp_dir.name) / "refreshed_cv.pdf"
        dummy_content = b"%PDF-1.4\n%Refreshed from Google Drive\n%%EOF"

        with patch("outreach.views.DEFAULT_PROFILE_PATH", self.profile_path), \
             patch("outreach.utils.cv_loader.download_and_cache_cv", return_value=(test_cache_target, dummy_content)):
            response = self.client.post(
                reverse("outreach:profile_manager"),
                {
                    "action": "refresh_cv_cache",
                    "cv_drive_url": "https://drive.google.com/file/d/1CvDriveTestLink/view",
                },
            )
            self.assertRedirects(response, reverse("outreach:profile_manager"))

    def test_get_drive_file_id_parsing(self):
        from outreach.utils.cv_loader import get_drive_file_id

        # Standard /file/d/<id>/view URL
        self.assertEqual(
            get_drive_file_id("https://drive.google.com/file/d/1abcXYZ_12345/view?usp=sharing"),
            "1abcXYZ_12345",
        )
        # Direct query parameter URL
        self.assertEqual(
            get_drive_file_id("https://drive.google.com/open?id=1abcXYZ_12345"),
            "1abcXYZ_12345",
        )
        self.assertEqual(
            get_drive_file_id("https://drive.google.com/uc?id=1abcXYZ_12345"),
            "1abcXYZ_12345",
        )
        # Raw alphanumeric ID
        self.assertEqual(
            get_drive_file_id("1abcXYZ_123456789012345678"),
            "1abcXYZ_123456789012345678",
        )
        # Invalid inputs
        with self.assertRaises(ValueError):
            get_drive_file_id("not_a_drive_url")
        with self.assertRaises(ValueError):
            get_drive_file_id("")

    def test_download_and_cache_cv_with_mocked_http(self):
        from outreach.utils.cv_loader import download_and_cache_cv

        test_cache = Path(self.tmp_dir.name) / "mocked_download_cv.pdf"
        valid_pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"

        mock_resp = MagicMock()
        mock_resp.read.return_value = valid_pdf
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = None

        with patch("urllib.request.OpenerDirector.open", return_value=mock_resp):
            cache_path, content = download_and_cache_cv(
                drive_url="https://drive.google.com/file/d/1CvDriveTestLink/view",
                force_refresh=True,
                cache_path=test_cache,
            )
            self.assertEqual(cache_path, test_cache)
            self.assertEqual(content, valid_pdf)
            self.assertTrue(test_cache.exists())
            self.assertEqual(test_cache.read_bytes(), valid_pdf)

    def test_download_and_cache_cv_private_error_diagnostics(self):
        from outreach.utils.cv_loader import download_and_cache_cv, DriveDownloadError

        test_cache = Path(self.tmp_dir.name) / "non_existent_cache.pdf"
        html_resp = b"<!DOCTYPE html><html><head><title>Google Drive - Sign In</title></head><body>Sign In</body></html>"

        mock_resp = MagicMock()
        mock_resp.read.return_value = html_resp
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = None

        with patch("urllib.request.OpenerDirector.open", return_value=mock_resp):
            with self.assertRaises(DriveDownloadError) as ctx:
                download_and_cache_cv(
                    drive_url="https://drive.google.com/file/d/1CvDriveTestLink/view",
                    force_refresh=True,
                    cache_path=test_cache,
                )
            self.assertIn("Anyone with the link can view", str(ctx.exception))
            self.assertIn("not publicly accessible", str(ctx.exception))

    def test_campaign_halt_on_drive_download_error(self):
        from outreach.models import CampaignRun, OutreachCampaign
        from outreach.tasks import send_automated_pings
        from outreach.utils.cv_loader import DriveDownloadError

        campaign = OutreachCampaign.objects.create(
            name="Test Research Outreach",
            target_industry="Natural Language Processing",
            subject_template="Subject",
            email_template="Body",
        )
        run = CampaignRun.objects.create(
            campaign=campaign,
            total=1,
            operation=CampaignRun.Operation.INITIAL,
        )

        with patch("outreach.utils.cv_loader.download_and_cache_cv", side_effect=DriveDownloadError("Mock private link")):
            result = send_automated_pings(
                campaign_id=campaign.pk,
                run_id=run.pk,
            )

        self.assertEqual(result["status"], "error")
        self.assertIn("Google Drive CV could not be fetched", result["error"])

        run.refresh_from_db()
        self.assertEqual(run.status, CampaignRun.RunStatus.FAILED)
        self.assertEqual(run.current_step, "cv_verification")

    def test_download_cv_view(self):
        with patch("outreach.views.DEFAULT_PROFILE_PATH", self.profile_path), \
             patch("outreach.utils.cv_loader.get_cached_cv_status", return_value={"exists": True, "path": str(self.pdf_path), "size_kb": 1.0, "filename": "Test_Brochure.pdf"}):
            response = self.client.get(reverse("outreach:download_cv"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "application/pdf")
            content = b"".join(response.streaming_content)
            self.assertEqual(content, self.dummy_pdf_bytes)

    def test_prompt_template_database_persistence_and_guard(self):
        from outreach.models import PromptTemplate

        # Verify unique keys per track: initial_pitch, followup_1, followup_2, followup_3
        p0 = PromptTemplate.get_or_seed_template("academic", 0)
        p1 = PromptTemplate.get_or_seed_template("academic", 1)
        p2 = PromptTemplate.get_or_seed_template("academic", 2)
        p3 = PromptTemplate.get_or_seed_template("academic", 3)

        self.assertEqual(p0.slug, "initial_pitch")
        self.assertEqual(p1.slug, "followup_1")
        self.assertEqual(p2.slug, "followup_2")
        self.assertEqual(p3.slug, "followup_3")

        # Custom user modification
        p0.system_prompt = "User modified custom system instruction."
        p0.save()

        # Initialization Guard check: get_or_create MUST NOT overwrite existing user edits
        reloaded = PromptTemplate.get_or_seed_template("academic", 0)
        self.assertEqual(reloaded.system_prompt, "User modified custom system instruction.")

    def test_candidate_profile_and_snippets_db_persistence(self):
        from outreach.models import CandidateProfile, ProjectSnippet

        profile = CandidateProfile.get_active_profile()
        profile.core_bio = "Custom permanent candidate bio in SQLite."
        profile.save()

        profile.snippets.all().delete()
        ProjectSnippet.objects.create(
            profile=profile,
            title="Custom Distributed System",
            tags="Go, Systems, Raft",
            summary="Built a 3-node fault-tolerant consensus engine.",
            order=0,
        )

        # Reload from DB
        active = CandidateProfile.get_active_profile()
        self.assertEqual(active.core_bio, "Custom permanent candidate bio in SQLite.")
        self.assertEqual(active.snippets.count(), 1)
        self.assertEqual(active.snippets.first().title, "Custom Distributed System")
