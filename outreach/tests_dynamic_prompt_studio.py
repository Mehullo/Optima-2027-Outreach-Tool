"""
Tests for Dynamic Prompt Loading, Template Sync, Draft Cache Invalidation, and Auto-Regeneration on Dispatch.
"""
from unittest.mock import MagicMock, patch

from django.test import Client as TestClient, TestCase
from django.urls import reverse

from outreach.generator import (
    BANNED_AI_VOCABULARY,
    call_vertex_gemini,
    generate_initial_outreach,
    sanitize_humanized_copy,
)
from outreach.mailer import prepare_email_for_send, send_outreach_email
from outreach.models import CandidateProfile, Client, Profile, PromptTemplate, Target


class DynamicPromptStudioTests(TestCase):
    def setUp(self):
        self.client = TestClient()
        self.profile = CandidateProfile.objects.create(
            candidate_name="Test Sender",
            department="Industrial and Systems Engineering",
            institution="IIT Kharagpur",
            cgpa="8.79",
            cv_drive_url="https://drive.google.com/file/d/test-cv/view",
        )
        self.target = Client.objects.create(
            company_name="Stanford University",
            contact_person="Prof. John Doe",
            email="johndoe@stanford.edu",
            industry="Computer Science",
            recent_papers_or_products="Graph Neural Networks and Combinatorial Optimization",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.NOT_CONTACTED,
        )

    def test_prompt_template_get_for_stage(self):
        """PromptTemplate.get_for_stage retrieves and seeds properly without caching."""
        pt = PromptTemplate.get_for_stage(stage="STAGE_0_INITIAL", track="academic")
        self.assertIsNotNone(pt)
        self.assertEqual(pt.stage, 0)
        self.assertIn("Test Sender", pt.system_instruction)
        self.assertIn("recipient_name", pt.jinja_template)

        # Test integer stage access
        pt1 = PromptTemplate.get_for_stage(stage=1, track="academic")
        self.assertEqual(pt1.stage, 1)

    def test_prompt_template_property_access_and_save(self):
        """Updating system_instruction and jinja_template updates system_prompt and user_template."""
        pt = PromptTemplate.get_for_stage(stage=0, track="academic")
        pt.system_instruction = "Custom system instructions for testing"
        pt.jinja_template = "Dear Professor {{recipient_name}},\n\nCustom template body."
        pt.save(update_fields=["system_instruction", "jinja_template"])

        pt.refresh_from_db()
        self.assertEqual(pt.system_prompt, "Custom system instructions for testing")
        self.assertEqual(pt.user_template, "Dear Professor {{recipient_name}},\n\nCustom template body.")

    def test_save_prompt_studio_endpoint_json(self):
        """save_prompt_studio endpoint updates PromptTemplate and returns success JSON."""
        url = reverse("outreach:save_prompt_studio")
        payload = {
            "stage": "STAGE_0_INITIAL",
            "track": "academic",
            "system_instruction": "Updated via JSON test API",
            "jinja_template": "Dear Professor {{recipient_name}},\n\nJinja body from JSON API.",
            "regenerate_unsent": "false",
        }
        response = self.client.post(url, data=payload, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        res_data = response.json()
        self.assertTrue(res_data["success"])

        pt = PromptTemplate.get_for_stage(stage="STAGE_0_INITIAL", track="academic")
        self.assertEqual(pt.system_instruction, "Updated via JSON test API")
        self.assertEqual(pt.jinja_template, "Dear Professor {{recipient_name}},\n\nJinja body from JSON API.")

    def test_save_prompt_studio_invalidates_unsent_drafts(self):
        """Setting regenerate_unsent=true resets draft_body and draft_subject across unsent targets."""
        # Setup targets with stale drafts
        t1 = Client.objects.create(
            company_name="MIT CSAIL",
            contact_person="Prof. Daniela Rus",
            email="rus@csail.mit.edu",
            status=Client.Status.DRAFT_GENERATED,
            draft_subject="Stale Subject 1",
            draft_body="Stale Body 1",
        )
        t2 = Client.objects.create(
            company_name="UC Berkeley",
            contact_person="Prof. Stuart Russell",
            email="russell@berkeley.edu",
            status=Client.Status.INITIAL_SENT,
            draft_subject="Sent Subject (Keep)",
            draft_body="Sent Body (Keep)",
        )

        url = reverse("outreach:save_prompt_studio")
        payload = {
            "stage": "STAGE_0_INITIAL",
            "track": "academic",
            "system_instruction": "New instructions",
            "jinja_template": "New template",
            "regenerate_unsent": "true",
        }
        response = self.client.post(url, data=payload, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(response.json()["cleared_drafts"], 1)

        t1.refresh_from_db()
        t2.refresh_from_db()

        self.assertFalse(t1.draft_subject)
        self.assertFalse(t1.draft_body)
        self.assertEqual(t2.draft_subject, "Sent Subject (Keep)")
        self.assertEqual(t2.draft_body, "Sent Body (Keep)")

    def test_prompt_studio_view_save_and_invalidate_action(self):
        """Action save_and_invalidate via HTML form resets unsent drafts."""
        t1 = Client.objects.create(
            company_name="Harvard SEAS",
            contact_person="Prof. David Parkes",
            email="parkes@harvard.edu",
            status=Client.Status.DRAFT_GENERATED,
            draft_subject="Old Subject",
            draft_body="Old Body",
        )

        post_data = {
            "action": "save_and_invalidate",
            "stage": "0",
            "target_type": "Academic",
            "system_prompt": "Updated instruction",
            "user_prompt": "Dear Professor {{recipient_name}},\n\nUpdated template.",
            "contact_person": "Prof. David Parkes",
            "title": "Professor",
            "company_name": "Harvard SEAS",
            "industry": "Computer Science",
            "recent_papers_or_products": "Mechanism Design",
        }
        response = self.client.post(reverse("outreach:prompt_studio"), data=post_data)
        self.assertEqual(response.status_code, 302)

        t1.refresh_from_db()
        self.assertFalse(t1.draft_body)
        self.assertFalse(t1.draft_subject)

    @patch("outreach.generator.call_vertex_gemini")
    def test_generate_initial_outreach_dynamic_generation(self, mock_gemini):
        """generate_initial_outreach uses dynamic PromptTemplate, renders Jinja, and applies constraints."""
        pt = PromptTemplate.get_for_stage(stage=0, track="academic")
        pt.jinja_template = (
            "Dear Professor {{recipient_name}},\n\n"
            "I'm Test Sender, an undergraduate studying **Industrial and Systems Engineering at IIT Kharagpur**. "
            "I currently work on computational modeling and simulation projects on campus.\n\n"
            "I have been exploring your research in {{industry}}, particularly {{recent_papers_or_products}}.\n\n"
            "I'd love to contribute to your research group as a voluntary **remote or hybrid research intern**.\n\n"
            "My CV is accessible [here]({{CV_DRIVE_URL}}). Would you be open to a 10-minute call?\n\n"
            "Best regards,\n"
            "{{sender_name}}"
        )
        pt.save()

        # Simulate Gemini returning customized body and subject
        mock_gemini.return_value = {
            "subject": "Research Internship Inquiry: Graph Neural Networks | Test Sender, IIT Kharagpur",
            "body": (
                "Dear Professor Doe,\n\n"
                "My name is Test Sender, an undergraduate studying **Industrial and Systems Engineering at IIT Kharagpur**.\n\n"
                "I read your recent work on Graph Neural Networks and Combinatorial Optimization.\n\n"
                "I would love to contribute to your team as a voluntary **remote or hybrid research intern**.\n\n"
                "My CV is attached [here](https://drive.google.com/file/d/test-cv/view). Could we schedule a 10-minute call?\n\n"
                "Best regards,\n"
                "Test Sender"
            ),
        }

        subj, body = generate_initial_outreach(self.target)
        self.target.refresh_from_db()

        self.assertEqual(subj, "Research Internship Inquiry: Graph Neural Networks | Test Sender, IIT Kharagpur")
        self.assertIn("**Industrial and Systems Engineering at IIT Kharagpur**", body)
        self.assertIn("**remote or hybrid research intern**", body)
        self.assertTrue(body.endswith("Best regards,\nTest Sender"))

        # Check banned vocabulary
        for bad in BANNED_AI_VOCABULARY:
            self.assertNotIn(bad.lower(), body.lower())

    @patch("outreach.generator.generate_initial_outreach")
    def test_prepare_email_for_send_auto_regenerates_when_draft_empty(self, mock_gen):
        """prepare_email_for_send calls generate_initial_outreach when draft_body is empty."""
        def set_draft(target):
            target.draft_subject = "Fresh Subject"
            target.draft_body = "Fresh Body"
            target.save(update_fields=["draft_subject", "draft_body"])
            return target.draft_subject, target.draft_body

        mock_gen.side_effect = set_draft

        self.target.draft_body = None
        self.target.draft_subject = None
        self.target.save()

        subj, body = prepare_email_for_send(self.target)
        self.assertEqual(subj, "Fresh Subject")
        self.assertEqual(body, "Fresh Body")
        mock_gen.assert_called_once_with(self.target)
