import json
import os
import shutil
import tempfile
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from outreach.context_engine import load_candidate_profile
from outreach.models import CampaignRun, Client, OutreachCampaign, TeamMember
from outreach.tasks import EmailGenerationResult


@override_settings(MAILBOX_ENCRYPTION_KEY="phase4-5-test-key")
class LocalStateMachineTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="testuser", password="password")
        self.profile = TeamMember.objects.create(
            user=self.user,
            role=TeamMember.Role.MEMBER,
            mailbox_email="test@domain.com",
            mailbox_app_password="app-password-123",
        )
        self.client_record = Client.objects.create(
            company_name="MIT CSAIL",
            contact_person="Prof. Leslie Kaelbling",
            email="leslie@csail.mit.edu",
            target_type=Client.TargetType.ACADEMIC,
            research_lab="Learning and Intelligent Systems",
            recent_papers_or_products="Robotic Task and Motion Planning",
            assigned_to=self.user,
        )

    def test_target_type_and_status_choices(self):
        self.assertEqual(self.client_record.target_type, Client.TargetType.ACADEMIC)
        self.assertEqual(self.client_record.status, Client.Status.NOT_CONTACTED)
        self.assertEqual(self.client_record.followup_count, 0)
        self.assertFalse(self.client_record.is_followup_due)

    def test_is_followup_due_timing(self):
        now = timezone.now()
        # Contacted 4 days ago (gap for round 1 is 3 days) -> Due
        self.client_record.status = Client.Status.INITIAL_SENT
        self.client_record.last_contacted_at = now - timedelta(days=4)
        self.client_record.followup_count = 0
        self.assertTrue(self.client_record.is_followup_due)

        # Contacted 1 day ago -> Not due
        self.client_record.last_contacted_at = now - timedelta(days=1)
        self.assertFalse(self.client_record.is_followup_due)

        # Max follow-ups reached -> Not due
        self.client_record.followup_count = 3
        self.client_record.last_contacted_at = now - timedelta(days=30)
        self.assertFalse(self.client_record.is_followup_due)

        # Has replied -> Not due
        self.client_record.followup_count = 1
        self.client_record.has_replied = True
        self.assertFalse(self.client_record.is_followup_due)


@override_settings(
    MAILBOX_ENCRYPTION_KEY="phase4-5-test-key",
    CELERY_TASK_ALWAYS_EAGER=True,
)
class ManualFollowupQueueTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="leaduser", password="password")
        self.profile = TeamMember.objects.create(
            user=self.user,
            role=TeamMember.Role.MEMBER,
            mailbox_email="lead@domain.com",
            mailbox_app_password="secretpassword",
            sender_name="Alex Lead",
            sender_role="Researcher",
        )
        self.client.force_login(self.user)

        # Create two clients
        now = timezone.now()
        self.due_client = Client.objects.create(
            company_name="Stanford NLP",
            contact_person="Prof. Christopher Manning",
            email="manning@cs.stanford.edu",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.INITIAL_SENT,
            last_contacted_at=now - timedelta(days=5),
            followup_count=0,
            assigned_to=self.user,
        )
        self.recent_client = Client.objects.create(
            company_name="Anthropic Research",
            contact_person="Dario Amodei",
            email="dario@anthropic.com",
            target_type=Client.TargetType.INDUSTRY,
            status=Client.Status.INITIAL_SENT,
            last_contacted_at=now - timedelta(days=1),
            followup_count=0,
            assigned_to=self.user,
        )

    def test_followup_queue_get_view(self):
        response = self.client.get(reverse("outreach:followup_queue"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Manual Follow-up Queue")
        self.assertContains(response, "Stanford NLP")
        self.assertContains(response, "Anthropic Research")
        self.assertEqual(response.context["due_count"], 1)

    @patch("outreach.tasks._send_single_email")
    @patch("outreach.tasks._generate_followup_result")
    def test_send_single_followup_manual_action(self, mock_gen, mock_send):
        mock_gen.return_value = EmailGenerationResult(
            "Following up on internship inquiry",
            "Dear Prof. Manning,\n\nFollowing up on my note...",
            "AI",
        )
        mock_send.return_value = (True, "Sent successfully")

        response = self.client.post(
            reverse("outreach:send_single_followup", args=[self.due_client.pk])
        )
        self.assertRedirects(response, reverse("outreach:followup_queue"))

        self.due_client.refresh_from_db()
        self.assertEqual(self.due_client.followup_count, 1)
        self.assertEqual(self.due_client.status, Client.Status.FOLLOWUP_SENT)
        mock_send.assert_called_once()

    @patch("outreach.tasks._send_single_email")
    @patch("outreach.tasks._generate_followup_result")
    def test_send_batch_due_followups(self, mock_gen, mock_send):
        mock_gen.return_value = EmailGenerationResult(
            "Following up on inquiry",
            "Checking in regarding opportunities...",
            "AI",
        )
        mock_send.return_value = (True, "Sent successfully")

        response = self.client.post(reverse("outreach:followup_queue"))
        # Only self.due_client should have been sent, self.recent_client should be skipped
        self.due_client.refresh_from_db()
        self.recent_client.refresh_from_db()

        self.assertEqual(self.due_client.followup_count, 1)
        self.assertEqual(self.recent_client.followup_count, 0)


@override_settings(
    MAILBOX_ENCRYPTION_KEY="phase4-5-test-key",
    CELERY_TASK_ALWAYS_EAGER=True,
)
class PromptStudioAndDraftTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="studio_user", password="password")
        self.profile = TeamMember.objects.create(
            user=self.user,
            role=TeamMember.Role.MEMBER,
            mailbox_email="studio@domain.com",
            mailbox_app_password="secretpassword",
            sender_name="Studio User",
            sender_role="Researcher",
        )
        self.client.force_login(self.user)
        self.target = Client.objects.create(
            company_name="DeepMind",
            contact_person="Demis Hassabis",
            email="demis@deepmind.com",
            target_type=Client.TargetType.INDUSTRY,
            industry="Artificial Intelligence",
            recent_papers_or_products="AlphaFold 3",
            assigned_to=self.user,
        )

    def test_prompt_studio_get_view(self):
        response = self.client.get(reverse("outreach:prompt_studio"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Live Prompt Studio")
        self.assertContains(response, "System Instruction")
        self.assertContains(response, "User Prompt Template")

    @override_settings(GOOGLE_CLOUD_PROJECT="")
    def test_prompt_studio_post_simulation(self):
        response = self.client.post(
            reverse("outreach:prompt_studio"),
            {
                "target_type": "Academic",
                "company_name": "UC Berkeley AI Research",
                "contact_person": "Prof. Pieter Abbeel",
                "title": "Professor",
                "industry": "Robotics & RL",
                "recent_papers_or_products": "Language Table robot learning",
                "system_prompt": "You are a research student.",
                "user_prompt": "Write email to {{contact_person}} at {{company}}.",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("test_result", response.context)
        result = response.context["test_result"]
        self.assertGreater(result["prompt_tokens"], 0)
        self.assertIn("Prof. Pieter Abbeel", result["assembled_prompt"])

    def test_prompt_studio_save_prompt(self):
        saved_system = "### ROLE & PERSONA\nCustom saved academic instruction."
        saved_user = "Dear {{contact_person}},\nCustom saved template."

        response = self.client.post(
            reverse("outreach:prompt_studio"),
            {
                "action": "save_prompt",
                "target_type": "Academic",
                "company_name": "Stanford AI Lab",
                "contact_person": "Prof. Percy Liang",
                "title": "Professor",
                "industry": "NLP",
                "recent_papers_or_products": "HELM",
                "system_prompt": saved_system,
                "user_prompt": saved_user,
            },
        )
        self.assertRedirects(response, reverse("outreach:prompt_studio") + "?track=Academic")

        # Verify page loads the newly saved prompt
        get_resp = self.client.get(reverse("outreach:prompt_studio") + "?track=Academic")
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "Custom saved academic instruction.")
        self.assertContains(get_resp, "Custom saved template.")

    @patch("outreach.views._generate_initial_email_result")
    def test_generate_draft_view(self, mock_gen):
        mock_gen.return_value = EmailGenerationResult(
            "Inquiry regarding AlphaFold research at DeepMind",
            "Dear Demis,\n\nI am reaching out regarding internship opportunities...",
            "AI",
        )
        response = self.client.post(
            reverse("outreach:generate_draft", args=[self.target.pk])
        )
        self.target.refresh_from_db()
        self.assertEqual(self.target.status, Client.Status.DRAFT_GENERATED)
        self.assertEqual(
            self.target.draft_subject,
            "Inquiry regarding AlphaFold research at DeepMind",
        )
        self.assertIn("Dear Demis", self.target.draft_body)


class ProfileManagerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="prof_user", password="password")
        self.client.force_login(self.user)
        self.test_dir = tempfile.mkdtemp()
        self.test_profile_path = os.path.join(self.test_dir, "candidate_profile.json")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_profile_manager_get_view(self):
        response = self.client.get(reverse("outreach:profile_manager"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Candidate Profile & Project Snippets")
        self.assertContains(response, "Tier 1: Core Bio Card")

    def test_profile_manager_save_profile(self):
        with patch("outreach.views.DEFAULT_PROFILE_PATH", self.test_profile_path):
            response = self.client.post(
                reverse("outreach:profile_manager"),
                {
                    "action": "save_profile",
                    "candidate_name": "Jane Doe",
                    "candidate_title": "Undergraduate Researcher",
                    "core_bio": "Senior Computer Science student at MIT specializing in distributed systems.",
                    "snippet_title[]": ["Raft Key-Value Engine"],
                    "snippet_tags[]": ["Systems, Go, Distributed"],
                    "snippet_summary[]": [
                        "Designed and benchmarked a 3-node Raft consensus store achieving low latency."
                    ],
                },
            )
            self.assertRedirects(response, reverse("outreach:profile_manager"))

            with open(self.test_profile_path, "r", encoding="utf-8") as f:
                data = json.load(f)

            self.assertEqual(data["candidate_name"], "Jane Doe")
            self.assertIn("MIT specializing", data["core_bio"])
            self.assertEqual(len(data["snippets"]), 1)
            self.assertEqual(data["snippets"][0]["title"], "Raft Key-Value Engine")
            self.assertIn("Go", data["snippets"][0]["tags"])

    def test_dynamic_cgpa_purge_and_profile_synchronization(self):
        from outreach.models import Profile, CandidateProfile
        from outreach.generator import get_candidate_context
        from outreach.context_engine import build_tier1_candidate_context

        # Verify alias works
        self.assertIs(Profile, CandidateProfile)

        # Update Profile with dynamic CGPA
        profile = CandidateProfile.get_active_profile()
        profile.candidate_name = "Test Sender"
        profile.department = "Industrial and Systems Engineering"
        profile.institution = "IIT Kharagpur"
        profile.cgpa = "8.95"
        profile.core_bio = "IIT Kharagpur ISE student (CGPA: {{cgpa}}/10)."
        profile.save()

        # Check model and property
        self.assertEqual(profile.full_name, "Test Sender")
        self.assertEqual(profile.cgpa, "8.95")

        # Test generator dynamic context builder
        ctx_str = get_candidate_context(profile)
        self.assertIn("Test Sender", ctx_str)
        self.assertIn("8.95", ctx_str)
        self.assertNotIn("8.79", ctx_str)

        # Test context engine bio replacement
        context_payload = build_tier1_candidate_context({"company": "Stanford", "industry": "AI"})
        self.assertIn("8.95", context_payload["core_bio"])
        self.assertNotIn("8.79", context_payload["core_bio"])
        self.assertEqual(context_payload["cgpa"], "8.95")

    def test_profile_manager_saves_cgpa_to_db_and_json(self):
        from outreach.models import CandidateProfile

        with patch("outreach.views.DEFAULT_PROFILE_PATH", self.test_profile_path):
            response = self.client.post(
                reverse("outreach:profile_manager"),
                {
                    "action": "save_profile",
                    "candidate_name": "Test Sender",
                    "candidate_title": "Undergraduate Researcher",
                    "department": "Industrial and Systems Engineering",
                    "institution": "IIT Kharagpur",
                    "cgpa": "9.10",
                    "core_bio": "B.Tech candidate (CGPA: {{cgpa}}/10) focused on ML and optimization.",
                },
            )
            self.assertRedirects(response, reverse("outreach:profile_manager"))

            # Verify in JSON file
            with open(self.test_profile_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.assertEqual(data.get("cgpa"), "9.10")
            self.assertEqual(data.get("department"), "Industrial and Systems Engineering")
            self.assertEqual(data.get("institution"), "IIT Kharagpur")

            # Verify in Database
            db_profile = CandidateProfile.objects.first()
            self.assertIsNotNone(db_profile)
            self.assertEqual(db_profile.cgpa, "9.10")
            self.assertEqual(db_profile.department, "Industrial and Systems Engineering")
            self.assertEqual(db_profile.institution, "IIT Kharagpur")

    def test_singleton_profile_get_active_profile_does_not_reset_user_changes(self):
        """Verify get_active_profile never overwrites saved user edits on subsequent invocations."""
        from outreach.models import CandidateProfile, Profile

        profile = CandidateProfile.get_active_profile()
        profile.cgpa = "9.45"
        profile.candidate_name = "Test S."
        profile.phone = "+91 9999999999"
        profile.target_research_domains = "Quantum Machine Learning"
        profile.save()

        # Call get_active_profile() repeatedly (simulating reloads and requests)
        p2 = CandidateProfile.get_active_profile()
        self.assertEqual(p2.id, profile.id)
        self.assertEqual(p2.cgpa, "9.45")
        self.assertEqual(p2.candidate_name, "Test S.")
        self.assertEqual(p2.phone, "+91 9999999999")
        self.assertEqual(p2.target_research_domains, "Quantum Machine Learning")

        # Verify via Profile alias
        p3 = Profile.get_active_profile()
        self.assertEqual(p3.cgpa, "9.45")
        self.assertEqual(p3.candidate_name, "Test S.")

    def test_profile_manager_post_updates_and_persists_snippets_and_optional_fields(self):
        """Verify profile_manager POST persists snippets, contact fields, and criteria to SQLite."""
        from outreach.models import CandidateProfile, ProjectSnippet

        with patch("outreach.views.DEFAULT_PROFILE_PATH", self.test_profile_path):
            response = self.client.post(
                reverse("outreach:profile_manager"),
                {
                    "action": "save_profile",
                    "candidate_name": "Test Sender",
                    "candidate_title": "Student Researcher",
                    "department": "Industrial and Systems Engineering",
                    "institution": "IIT Kharagpur",
                    "cgpa": "9.25",
                    "email": "test.sender@optima-example.org",
                    "phone": "+91 9000000000",
                    "core_bio": "Updated bio summary for testing.",
                    "target_research_domains": "Robotics, Control Systems",
                    "target_exclusion_criteria": "Wet-lab biology",
                    "snippet_title[]": ["Raft Distributed Engine", "Graph Neural Networks"],
                    "snippet_tags[]": ["Go, Distributed", "PyTorch, Graph"],
                    "snippet_summary[]": [
                        "Built high-throughput consensus storage.",
                        "Trained GNNs for topological anomaly detection.",
                    ],
                },
            )
            self.assertRedirects(response, reverse("outreach:profile_manager"))

            active = CandidateProfile.get_active_profile()
            self.assertEqual(active.cgpa, "9.25")
            self.assertEqual(active.email, "test.sender@optima-example.org")
            self.assertEqual(active.phone, "+91 9000000000")
            self.assertEqual(active.target_research_domains, "Robotics, Control Systems")

            snippets = list(active.snippets.order_by("order"))
            self.assertEqual(len(snippets), 2)
            self.assertEqual(snippets[0].title, "Raft Distributed Engine")
            self.assertEqual(snippets[0].tags, "Go, Distributed")
            self.assertEqual(snippets[1].title, "Graph Neural Networks")

    def test_profile_manager_get_loads_directly_from_database_singleton(self):
        """Verify profile_manager GET renders database values directly with zero reset to defaults."""
        from outreach.models import CandidateProfile

        active = CandidateProfile.get_active_profile()
        active.cgpa = "9.88"
        active.institution = "IIT Kharagpur Advanced Lab"
        active.core_bio = "Direct database bio string."
        active.save()

        with patch("outreach.views.DEFAULT_PROFILE_PATH", self.test_profile_path):
            response = self.client.get(reverse("outreach:profile_manager"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["profile"]["cgpa"], "9.88")
            self.assertEqual(response.context["profile"]["institution"], "IIT Kharagpur Advanced Lab")
            self.assertIn("Direct database bio string.", response.content.decode("utf-8"))

