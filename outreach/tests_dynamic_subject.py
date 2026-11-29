import json
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.test.utils import override_settings

from .models import Client, OutboundEmail
from .tasks import (
    _EMAIL_RESPONSE_SCHEMA,
    _generate_followup_result,
    _generate_initial_email_result,
    _initial_email_prompt,
    _static_followup_result,
    format_dynamic_subject,
)


@override_settings(
    EMAIL_HOST_USER="test.sender@optima-example.org",
    EMAIL_HOST_PASSWORD="mock-app-password",
    ALLOW_STATIC_EMAIL_FALLBACK=True,
)
class DynamicSubjectLineTests(TestCase):
    def setUp(self):
        self.academic_client = Client.objects.create(
            company_name="Stanford University",
            contact_person="Prof. Percy Liang",
            email="pliang@cs.stanford.test",
            target_type=Client.TargetType.ACADEMIC,
            industry="Natural Language Processing",
            recent_papers_or_products="Foundation Model Benchmarking & Safety",
        )
        self.industry_client = Client.objects.create(
            company_name="Zepto Logistics",
            contact_person="Aadit Palicha",
            email="aadit@zepto.test",
            target_type=Client.TargetType.INDUSTRY,
            industry="Quick Commerce & Supply Chain",
            recent_papers_or_products="Dark Store Dispatch Optimization",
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

    def test_schema_definition(self):
        self.assertIn("subject", _EMAIL_RESPONSE_SCHEMA["properties"])
        self.assertIn("body", _EMAIL_RESPONSE_SCHEMA["properties"])
        self.assertIn("description", _EMAIL_RESPONSE_SCHEMA["properties"]["subject"])
        self.assertEqual(_EMAIL_RESPONSE_SCHEMA["required"], ["subject", "body"])

    def test_format_dynamic_subject_academic_valid(self):
        subj = "Research Internship Inquiry: Stochastic Facility Location | Test Sender, IIT Kharagpur"
        res = format_dynamic_subject(
            subj,
            target_type="Academic",
            industry="Operations Research",
        )
        self.assertEqual(res, "Research Internship Inquiry: Stochastic Facility Location | Test Sender, IIT Kharagpur")

    def test_format_dynamic_subject_academic_game_theoretic(self):
        subj = "Research Internship Inquiry: Game-Theoretic Pricing Models | Test Sender, IIT Kharagpur"
        res = format_dynamic_subject(
            subj,
            target_type="Academic",
            industry="Industrial Engineering",
        )
        self.assertEqual(res, "Research Internship Inquiry: Game-Theoretic Pricing Models | Test Sender, IIT Kharagpur")

    def test_format_dynamic_subject_academic_missing_prefix_and_suffix(self):
        subj = "Discrete-Event Simulation"
        res = format_dynamic_subject(
            subj,
            target_type="Academic",
            industry="Industrial Engineering",
        )
        self.assertEqual(
            res,
            "Research Internship Inquiry: Discrete-Event Simulation | Test Sender, IIT Kharagpur",
        )

    def test_format_dynamic_subject_academic_placeholder_cleaning(self):
        subj = "Research Internship Inquiry: [Specific Topic / Paper Keyword] | Test Sender, IIT Kharagpur"
        res = format_dynamic_subject(
            subj,
            target_type="Academic",
            industry="Combinatorial Optimization",
        )
        self.assertNotIn("[", res)
        self.assertNotIn("Specific Topic", res)
        self.assertIn("Combinatorial Optimization", res)
        self.assertTrue(res.startswith("Research Internship Inquiry:"))
        self.assertTrue(res.endswith("| Test Sender, IIT Kharagpur"))

    def test_format_dynamic_subject_industry_valid(self):
        subj = "Internship Inquiry: Dark Store Simulation & Picking Optimization | Test Sender, IIT Kharagpur"
        res = format_dynamic_subject(
            subj,
            target_type="Industry",
            industry="Quick Commerce",
        )
        self.assertEqual(
            res,
            "Internship Inquiry: Dark Store Simulation & Picking Optimization | Test Sender, IIT Kharagpur",
        )

    def test_format_dynamic_subject_industry_auto_prefix(self):
        subj = "Inventory Telemetry | Test Sender, IIT Kharagpur"
        res = format_dynamic_subject(
            subj,
            target_type="Industry",
            industry="Logistics",
        )
        self.assertEqual(
            res,
            "Internship Inquiry: Inventory Telemetry | Test Sender, IIT Kharagpur",
        )

    def test_format_dynamic_subject_removes_em_dashes(self):
        subj = "Research Internship Inquiry — Stochastic Optimization — Test Sender"
        res = format_dynamic_subject(
            subj,
            target_type="Academic",
            industry="Optimization",
        )
        self.assertNotIn("—", res)
        self.assertNotIn("–", res)
        self.assertTrue(res.startswith("Research Internship Inquiry:"))
        self.assertTrue(res.endswith("| Test Sender, IIT Kharagpur"))

    def test_initial_prompt_contains_dynamic_subject_rules(self):
        prompt_academic, _ = _initial_email_prompt(self.academic_client, self.sender_profile, None)
        self.assertIn("Research Internship Inquiry: [Specific Topic / Paper Keyword] | Test Sender, IIT Kharagpur", prompt_academic)
        self.assertIn("Negative Constraint: Never output generic placeholders", prompt_academic)

        prompt_industry, _ = _initial_email_prompt(self.industry_client, self.sender_profile, None)
        self.assertIn("Internship Inquiry: [Specific Product Area / Engineering Challenge] | Test Sender, IIT Kharagpur", prompt_industry)

    @patch("outreach.tasks._generate_content_with_retry")
    @patch("outreach.tasks._is_vertex_configured", return_value=True)
    def test_generate_initial_email_uses_gemini_generated_subject(self, mock_is_vertex, mock_generate):
        mock_resp = MagicMock()
        mock_resp.text = json.dumps({
            "subject": "Research Internship Inquiry: Stochastic Facility Location | Test Sender, IIT Kharagpur",
            "body": "Dear Professor Liang,\n\nI have read your paper on benchmark models.\n\nSincerely,\nTest Sender",
        })
        mock_resp.parsed = None
        mock_generate.return_value = mock_resp

        result = _generate_initial_email_result(self.academic_client, self.sender_profile)
        self.assertTrue(result.can_send)
        # CRITICAL: Must use the subject generated by Gemini without clobbering to "Internship Inquiry - Stanford"
        self.assertEqual(
            result.subject,
            "Research Internship Inquiry: Stochastic Facility Location | Test Sender, IIT Kharagpur",
        )

    def test_followup_static_result_thread_continuity(self):
        self.academic_client.draft_subject = "Research Internship Inquiry: Combinatorial Optimization | Test Sender, IIT Kharagpur"
        self.academic_client.save()

        res = _static_followup_result(self.academic_client, 1, self.sender_profile)
        self.assertEqual(
            res.subject,
            "Re: Research Internship Inquiry: Combinatorial Optimization | Test Sender, IIT Kharagpur",
        )

    @patch("outreach.tasks._generate_content_with_retry")
    @patch("outreach.tasks._is_vertex_configured", return_value=True)
    def test_generate_followup_gets_previous_subject_context(self, mock_is_vertex, mock_generate):
        initial_subject = "Research Internship Inquiry: Multi-Tier Supply Chains | Test Sender, IIT Kharagpur"
        OutboundEmail.objects.create(
            client=self.academic_client,
            subject=initial_subject,
            body="Initial body text",
            status=OutboundEmail.DeliveryStatus.SENT,
        )

        mock_resp = MagicMock()
        mock_resp.text = json.dumps({
            "subject": f"Re: {initial_subject}",
            "body": "Dear Professor Liang,\n\nFollowing up on my previous note.\n\nSincerely,\nTest Sender",
        })
        mock_resp.parsed = None
        mock_generate.return_value = mock_resp

        result = _generate_followup_result(self.academic_client, 1, self.sender_profile)
        self.assertTrue(result.can_send)
        self.assertEqual(result.subject, f"Re: {initial_subject}")

        # Verify that contents_prompt given to Gemini had the previously sent email subject in context
        call_kwargs = mock_generate.call_args[1]
        sent_contents = call_kwargs["contents"]
        self.assertIn(f"Previously Sent Email Subject: {initial_subject}", sent_contents)
        self.assertIn(f"Expected Thread Subject: Re: {initial_subject}", sent_contents)

    def test_followup_no_duplicate_re(self):
        self.academic_client.draft_subject = "Re: Re: Research Internship Inquiry: Discrete-Event Simulation | Test Sender, IIT Kharagpur"
        self.academic_client.save()

        res = _static_followup_result(self.academic_client, 2, self.sender_profile)
        self.assertEqual(
            res.subject,
            "Re: Research Internship Inquiry: Discrete-Event Simulation | Test Sender, IIT Kharagpur",
        )


class DepartmentSubjectGuardrailTests(TestCase):
    def setUp(self):
        self.academic_client = Client.objects.create(
            company_name="Indian Institute of Technology Bombay",
            contact_person="Prof. Data Scientist",
            email="prof@iitb.test",
            target_type=Client.TargetType.ACADEMIC,
            industry="Centre for Machine Intelligence and Data Science (C-MInDS)",
            recent_papers_or_products="",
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

    def test_map_department_to_ai_ml_subfield(self):
        from outreach.generator import map_department_to_ai_ml_subfield

        cases = [
            ("Centre for Machine Intelligence and Data Science (C-MInDS)", "Applied Machine Learning"),
            ("Computer Science & Engineering", "Deep Learning & Optimization"),
            ("Electrical Engineering", "Signal Processing & ML"),
            ("Industrial and Systems Engineering", "AI-Driven Operations & Optimization"),
            ("Department of Mathematics", "Statistical Learning Theory"),
            ("Economics", "Applied ML & Causal Inference"),
            ("Biomedical Engineering", "Medical Image Segmentation & AI"),
            ("Robotics Research Centre", "Reinforcement Learning & Control"),
            ("Unknown Dept", "Applied Machine Learning & AI"),
        ]
        for dept, expected in cases:
            self.assertEqual(map_department_to_ai_ml_subfield(dept), expected)

    def test_sanitize_subject_line_blocks_banned_depts(self):
        from outreach.generator import sanitize_subject_line

        raw = "Research Internship Inquiry: Centre for Machine Intelligence and Data Science (C-MInDS) | Test Sender, IIT Kharagpur"
        res = sanitize_subject_line(raw, "Centre for Machine Intelligence and Data Science (C-MInDS)")
        self.assertNotIn("Centre", res)
        self.assertNotIn("C-MInDS", res)
        self.assertEqual(res, "Research Internship Inquiry: Applied Machine Learning | Test Sender, IIT Kharagpur")

        raw_dept = "Research Internship Inquiry: Department of Computer Science | Test Sender, IIT Kharagpur"
        res_dept = sanitize_subject_line(raw_dept, "Department of Computer Science")
        self.assertNotIn("Department", res_dept)
        self.assertEqual(res_dept, "Research Internship Inquiry: Deep Learning & Optimization | Test Sender, IIT Kharagpur")

    def test_sanitize_subject_line_retains_valid_technical_topic(self):
        from outreach.generator import sanitize_subject_line

        raw = "Research Internship Inquiry: Multimodal Representation Learning | Test Sender, IIT Kharagpur"
        res = sanitize_subject_line(raw, "Computer Science")
        self.assertEqual(res, "Research Internship Inquiry: Multimodal Representation Learning | Test Sender, IIT Kharagpur")

    @patch("outreach.tasks._generate_content_with_retry")
    @patch("outreach.tasks._is_vertex_configured", return_value=True)
    def test_generate_initial_email_sanitizes_leaked_department_subject(self, mock_is_vertex, mock_generate):
        mock_resp = MagicMock()
        mock_resp.text = json.dumps({
            "subject": "Research Internship Inquiry: Centre for Machine Intelligence and Data Science (C-MInDS) | Test Sender, IIT Kharagpur",
            "body": "Dear Professor,\n\nI am writing to inquire about research internship opportunities in AI.\n\nSincerely,\nTest Sender",
        })
        mock_resp.parsed = None
        mock_generate.return_value = mock_resp

        result = _generate_initial_email_result(self.academic_client, self.sender_profile)
        self.assertTrue(result.can_send)
        self.assertNotIn("Centre", result.subject)
        self.assertNotIn("C-MInDS", result.subject)
        self.assertEqual(
            result.subject,
            "Research Internship Inquiry: Applied Machine Learning | Test Sender, IIT Kharagpur",
        )

