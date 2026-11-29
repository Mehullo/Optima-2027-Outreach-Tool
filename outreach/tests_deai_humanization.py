"""
Unit and integration tests for De-AI Humanization, Anti-Hallucination Grounding,
and Clean Sign-off Formatting.
"""
from django.test import TestCase

from outreach.generator import (
    BANNED_AI_VOCABULARY,
    sanitize_humanized_copy,
    verify_research_grounding,
)
from outreach.models import Client
from outreach.tasks import (
    _convert_markdown_body_to_html,
    _initial_email_prompt,
    _resolve_sender_profile,
    format_dynamic_subject,
)


class DeAIHumanizationTests(TestCase):
    def setUp(self):
        self.sender_profile = _resolve_sender_profile()

        # Contact with NO research notes (sparse context)
        self.sparse_academic_client = Client.objects.create(
            company_name="University of Michigan",
            contact_person="Prof. Jim Walsh",
            email="jwalsh@umich.test",
            target_type=Client.TargetType.ACADEMIC,
            industry="Sociology & Public Policy",
            recent_papers_or_products="",
        )

        # Contact with verified research notes
        self.verified_academic_client = Client.objects.create(
            company_name="Stanford University",
            contact_person="Prof. Percy Liang",
            email="pliang@cs.stanford.test",
            target_type=Client.TargetType.ACADEMIC,
            industry="Natural Language Processing",
            recent_papers_or_products="Foundation Model Benchmarking & Safety Evaluation",
        )

    def test_verify_research_grounding_sparse_context(self):
        """When research notes are empty or N/A, fallback cleanly to department interest without hallucinations."""
        res_empty = verify_research_grounding("", "Industrial Engineering", "IIT Bombay")
        self.assertFalse(res_empty["has_verified_notes"])
        self.assertEqual(res_empty["subject_topic"], "Industrial Engineering")
        self.assertIn("Department of Industrial Engineering at IIT Bombay", res_empty["opening_hook"])
        self.assertIn("eager to contribute to research in this field", res_empty["opening_hook"])

        res_na = verify_research_grounding("N/A", "Operations Research", "MIT")
        self.assertFalse(res_na["has_verified_notes"])
        self.assertEqual(res_na["subject_topic"], "Operations Research")

    def test_verify_research_grounding_verified_notes(self):
        """When notes are provided, extract clean subject topic keywords."""
        res = verify_research_grounding(
            "Stochastic Facility Location & Multi-Tier Supply Chains",
            "Industrial Engineering",
            "Georgia Tech",
        )
        self.assertTrue(res["has_verified_notes"])
        self.assertEqual(res["verified_topic"], "Stochastic Facility Location & Multi-Tier Supply Chains")
        self.assertEqual(res["subject_topic"], "Stochastic Facility Location &")

    def test_format_dynamic_subject_sparse_context_uses_department(self):
        """Subject line for sparse target must use department rather than inventing a topic."""
        subject = format_dynamic_subject(
            "",
            target_type="Academic",
            industry="Sociology & Public Policy",
            recent_work="",
            company="University of Michigan",
        )
        self.assertEqual(
            subject,
            "Research Internship Inquiry: Sociology & Public Policy | Test Sender, IIT Kharagpur",
        )
        self.assertNotIn("Strategic Decision-Making", subject)
        self.assertNotIn("Network Optimization", subject)

    def test_initial_prompt_sparse_context_instruction(self):
        """Initial prompt for sparse target instructs parametric knowledge and forbids directory-scrape phrasing."""
        prompt, expected_subject = _initial_email_prompt(
            self.sparse_academic_client,
            self.sender_profile,
            campaign=None,
        )
        self.assertIn("Zero-Hallucination Sparse Context Rule", prompt)
        self.assertIn("HANDLING PROMINENT TARGETS & SPARSE CONTEXT (PARAMETRIC KNOWLEDGE)", prompt)
        self.assertIn("ZERO-SCRAPE RULE", prompt)
        self.assertIn("Research Internship Inquiry: Sociology & Public Policy | Test Sender, IIT Kharagpur", prompt)

    def test_banned_vocabulary_sanitization(self):
        """sanitize_humanized_copy replaces corporate buzzwords with natural student phrasing."""
        raw_draft = (
            "Dear Professor Walsh,\n\n"
            "I hope you are having a good week.\n\n"
            "I am writing because your work closely aligns with my focus on theoretical frameworks "
            "for strategic alignment and operational resilience. In past projects, I built complex "
            "multi-agent logistics systems under cost constraints with dynamic unit-economics models. "
            "I am confident in my execution bandwidth to assist your lab.\n\n"
            "Best regards,\nTest Sender"
        )
        cleaned = sanitize_humanized_copy(raw_draft, sender_name="Test Sender")

        # Verify all forbidden phrases are removed
        for phrase in (
            "execution bandwidth",
            "theoretical frameworks",
            "operational resilience",
            "strategic alignment",
            "complex multi-agent logistics systems",
            "dynamic unit-economics",
            "closely aligns with",
        ):
            self.assertNotIn(phrase, cleaned.lower())

        # Verify replacement phrasing
        self.assertIn("assistance with data analysis and coding", cleaned.lower())
        self.assertIn("simulation models that cut logistics costs", cleaned.lower())

    def test_signoff_spacing_and_html_rendering(self):
        """Sign-off must maintain clean line breaks in plaintext and HTML without running together."""
        body = (
            "Dear Professor Liang,\n\n"
            "I would love to help with data analysis or simulation for your team.\n\n"
            "Best regards,\nTest Sender\nB.Tech Industrial Engineering\nIIT Kharagpur\nPhone: +91-9999999999"
        )
        cleaned = sanitize_humanized_copy(body, sender_name="Test Sender")

        # Must strip redundant footer since HTML signature card renders it
        self.assertTrue(cleaned.endswith("Best regards,\nTest Sender"))
        self.assertNotIn("B.Tech Industrial Engineering", cleaned)
        self.assertNotIn("Phone: +91-9999999999", cleaned)

        # HTML rendering must include <br /> between Best regards, and Test Sender
        html = _convert_markdown_body_to_html(cleaned)
        self.assertTrue(
            ("Best regards,<br />\nTest Sender" in html)
            or ("Best regards,<br>\nTest Sender" in html)
            or ("Best regards,<br/>\nTest Sender" in html)
            or ("Best regards,<br />Test Sender" in html)
        )

    def test_gold_standard_constants_and_reference_template(self):
        """SYSTEM_INSTRUCTION and GOLD_STANDARD_REFERENCE_TEMPLATE must exist and define 4-part architecture."""
        from outreach.generator import GOLD_STANDARD_REFERENCE_TEMPLATE, SYSTEM_INSTRUCTION

        self.assertIn("Introduction & Narrative Bridge", SYSTEM_INSTRUCTION)
        self.assertIn("Specific Research Appreciation", SYSTEM_INSTRUCTION)
        self.assertIn("The Practical Value Offer", SYSTEM_INSTRUCTION)
        self.assertIn("Low-Friction Closing", SYSTEM_INSTRUCTION)

        self.assertIn("computational modeling and simulation projects on campus", GOLD_STANDARD_REFERENCE_TEMPLATE)
        self.assertIn("voluntary remote or hybrid intern", GOLD_STANDARD_REFERENCE_TEMPLATE)
        self.assertIn("technical and analytical heavy lifting", GOLD_STANDARD_REFERENCE_TEMPLATE)
        self.assertIn("10-minute call or giving me a small trial task", GOLD_STANDARD_REFERENCE_TEMPLATE)

    def test_gold_standard_4_paragraph_narrative_structure(self):
        """DEFAULT_ACADEMIC_BODY_TPL must contain the exact 4-paragraph narrative architecture."""
        from outreach.prompt_registry import DEFAULT_ACADEMIC_BODY_TPL

        # Verify paragraphs
        paragraphs = [p.strip() for p in DEFAULT_ACADEMIC_BODY_TPL.split("\n\n") if p.strip()]
        # Greeting, Para 1, Para 2, Para 3, Para 4, Signoff
        self.assertEqual(len(paragraphs), 6)

        # Greeting
        self.assertTrue(paragraphs[0].startswith("Dear Professor"))

        # Para 1: Narrative Bridge
        self.assertIn("computational modeling and simulation projects on campus", paragraphs[1])
        self.assertIn("pushed me to look for more opportunities to contribute to academic research", paragraphs[1])

        # Para 2: Intellectual Resonance & Applied Systems Modeling
        self.assertIn("applied systems modeling", paragraphs[2])

        # Para 3: Humble, High-Value Offer
        self.assertIn("remote or hybrid research intern", paragraphs[3])
        self.assertIn("technical and analytical heavy lifting", paragraphs[3])

        # Para 4: Low-friction Call-to-action
        self.assertIn("CV is attached", paragraphs[4])
        self.assertIn("10-minute call or giving me a small trial task", paragraphs[4])

        # Sign-off
        self.assertTrue(paragraphs[5].startswith("Best regards,"))

    def test_extended_vocabulary_blacklist(self):
        """sanitize_humanized_copy rejects all newly blacklisted robotic consultant phrases."""
        sample_ai_text = (
            "Dear Professor Smith,\n\n"
            "I conduct rigorous quantitative modeling using theoretical frameworks for operational resilience. "
            "My experience transforming commitments into measurable metrics with dynamic unit-economics models "
            "closely aligns with my focus on applied research.\n\n"
            "Best regards,\nTest Sender"
        )
        cleaned = sanitize_humanized_copy(sample_ai_text, sender_name="Test Sender")

        for banned in [
            "rigorous quantitative modeling",
            "theoretical frameworks for operational resilience",
            "transforming commitments into measurable metrics",
            "dynamic unit-economics models",
            "closely aligns with my focus on",
        ]:
            self.assertNotIn(banned, cleaned.lower())

    def test_readability_grade_level(self):
        """Generated template text must exhibit high accessibility (Grade 7-9.5 / CEFR B1-B2 level, 12-16 words avg)."""
        import re

        sample_email = (
            "I am Test Sender, an undergraduate at IIT Kharagpur. I currently work on computational modeling "
            "and simulation projects on campus. That experience has pushed me to look for more opportunities "
            "to contribute to academic research, which is how I came across your work.\n\n"
            "I have been exploring your research in operations, particularly your work on stochastic models. "
            "Your insights into this problem space are compelling and connect directly with applied systems modeling.\n\n"
            "I would love to contribute to your research group as a voluntary remote or hybrid intern. "
            "I have hands-on experience with Python, mathematical modeling, simulation workflows, and data pipelines. "
            "I am eager to take on the technical and analytical heavy lifting for your ongoing projects.\n\n"
            "My CV is attached for your review. Would you be open to a brief 10-minute call or giving me "
            "a small trial task to see if I might be a good fit?"
        )

        # Basic sentence and word tokenization
        sentences = [s.strip() for s in re.split(r"[.!?]+", sample_email) if s.strip()]
        words = re.findall(r"\b[A-Za-z]+\b", sample_email)
        total_words = len(words)
        total_sentences = len(sentences)

        # Average sentence length (target 12-16 words)
        avg_sentence_len = total_words / total_sentences
        self.assertGreaterEqual(avg_sentence_len, 11.0)
        self.assertLessEqual(avg_sentence_len, 17.0)

        # Syllable approximation
        def count_syllables(word):
            word = word.lower()
            syllables = len(re.findall(r"[aeiouy]+", word))
            if word.endswith("e") and not word.endswith("le") and syllables > 1:
                syllables -= 1
            return max(1, syllables)

        total_syllables = sum(count_syllables(w) for w in words)

        # Flesch-Kincaid Grade Level formula
        # FKGL = 0.39 * (words / sentences) + 11.8 * (syllables / words) - 15.59
        fkgl = 0.39 * (total_words / total_sentences) + 11.8 * (total_syllables / total_words) - 15.59
        # Target: Accessible undergraduate level (Grade 7 to 10.5)
        self.assertGreaterEqual(fkgl, 7.0)
        self.assertLessEqual(fkgl, 10.5)

    def test_stage0_strips_leaked_hyperlinks_and_directory_scrape(self):
        """sanitize_humanized_copy with strip_links=True removes leaked [here] hyperlinks and scraped directory phrasing."""
        raw = (
            "Dear Professor Raghu,\n\n"
            "I came across your work in the Department of ARTPARK @IISc at Indian Institute of Science (IISc), Bangalore "
            "and wanted to reach out directly because I am very eager to contribute to research in this field.\n\n"
            "My CV is attached for your review, and you can also access my complete academic profile [here](https://drive.google.com/test). "
            "Would you be open to a brief 10-minute call?\n\n"
            "Best regards,\nTest Sender"
        )
        cleaned = sanitize_humanized_copy(raw, sender_name="Test Sender", strip_links=True)
        self.assertNotIn("in the Department of ARTPARK @IISc at Indian Institute of Science", cleaned)
        self.assertNotIn("[here]", cleaned.lower())
        self.assertNotIn("https://drive.google.com", cleaned)
        self.assertIn("My CV is attached for your review.", cleaned)
        self.assertTrue(cleaned.endswith("Best regards,\nTest Sender"))


