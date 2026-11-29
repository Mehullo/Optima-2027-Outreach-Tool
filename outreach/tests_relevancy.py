"""
Unit and integration tests for Target Profile Configuration, AI Relevancy Screening,
Chunked Batch Execution, Target Scope Filtering, and Irrelevant Contact Purge.
"""
import json
from unittest.mock import MagicMock, patch

from django.test import Client as TestClient, TestCase
from django.urls import reverse

from outreach.models import CandidateProfile, Client, RelevanceStatus, Target
from outreach.services.relevancy_screener import (
    _heuristic_fallback_evaluation,
    evaluate_target_relevance,
    get_screenable_targets,
    screen_batch_targets,
    screen_targets,
)


class TargetRelevancyModelTests(TestCase):
    def setUp(self):
        self.profile = CandidateProfile.get_active_profile()

    def test_candidate_profile_target_fields(self):
        """Verify Optima sponsor targeting criteria fields exist on CandidateProfile with default values."""
        self.assertTrue(hasattr(self.profile, "target_research_domains"))
        self.assertTrue(hasattr(self.profile, "target_sponsor_criteria"))
        self.assertTrue(hasattr(self.profile, "target_exclusion_criteria"))
        self.assertIn("Automobile", self.profile.target_sponsor_criteria)
        self.assertIn("spam", self.profile.target_exclusion_criteria.lower())

        data = self.profile.to_dict()
        self.assertIn("target_sponsor_criteria", data)
        self.assertIn("target_research_domains", data)
        self.assertIn("target_exclusion_criteria", data)

    def test_target_client_properties_and_relevance_status(self):
        """Verify Target/Client has relevance status choices and property accessors."""
        target = Client.objects.create(
            company_name="Stanford University",
            contact_person="Prof. John Doe",
            industry="Operations Research",
            email="jdoe@stanford.test",
            recent_papers_or_products="Stochastic simulation of supply chains",
            keywords="Focuses on discrete-event modeling",
        )

        self.assertEqual(target.full_name, "Prof. John Doe")
        self.assertEqual(target.department, "Operations Research")
        self.assertEqual(target.university, "Stanford University")
        self.assertEqual(target.recent_papers, "Stochastic simulation of supply chains")
        self.assertEqual(target.comments, "Focuses on discrete-event modeling")
        self.assertEqual(target.relevance_status, RelevanceStatus.UNCHECKED)
        self.assertIn(target.relevance_reason, ["", None])

        target.relevance_status = RelevanceStatus.RELEVANT
        target.relevance_reason = "Direct match with operations research and stochastic modeling"
        target.save()

        refreshed = Client.objects.get(pk=target.pk)
        self.assertEqual(refreshed.relevance_status, RelevanceStatus.RELEVANT)
        self.assertEqual(refreshed.relevance_reason, "Direct match with operations research and stochastic modeling")


class RelevancyScopeFilteringTests(TestCase):
    def setUp(self):
        # 1. Unsent target (Not Contacted) -> SHOULD BE INCLUDED
        self.unsent = Client.objects.create(
            company_name="MIT",
            contact_person="Prof. Unsent",
            email="unsent@mit.test",
            status=Client.Status.NOT_CONTACTED,
            relevance_status=RelevanceStatus.UNCHECKED,
            followup_stage=0,
        )
        # 2. Drafted target -> SHOULD BE INCLUDED
        self.drafted = Client.objects.create(
            company_name="Stanford",
            contact_person="Prof. Drafted",
            email="drafted@stanford.test",
            status=Client.Status.DRAFT_GENERATED,
            relevance_status=RelevanceStatus.UNCHECKED,
            followup_stage=0,
        )
        # 3. Initial sent target (followup_stage = 0) -> SHOULD BE INCLUDED
        self.initial_sent = Client.objects.create(
            company_name="CMU",
            contact_person="Prof. Initial",
            email="initial@cmu.test",
            status=Client.Status.INITIAL_SENT,
            relevance_status=RelevanceStatus.UNCHECKED,
            followup_stage=0,
            followup_count=0,
        )
        # 4. Target with Follow-up 1 sent -> MUST BE EXCLUDED
        self.followup_sent = Client.objects.create(
            company_name="Harvard",
            contact_person="Prof. Followup",
            email="followup@harvard.test",
            status=Client.Status.FOLLOWUP_SENT,
            relevance_status=RelevanceStatus.UNCHECKED,
            followup_stage=1,
            followup_count=1,
        )
        # 5. Target marked Replied -> MUST BE EXCLUDED
        self.replied = Client.objects.create(
            company_name="Berkeley",
            contact_person="Prof. Replied",
            email="replied@berkeley.test",
            status=Client.Status.REPLIED,
            relevance_status=RelevanceStatus.UNCHECKED,
            has_replied=True,
        )
        # 6. Target marked Bounced -> MUST BE EXCLUDED
        self.bounced = Client.objects.create(
            company_name="Caltech",
            contact_person="Prof. Bounced",
            email="bounced@caltech.test",
            status=Client.Status.BOUNCED,
            relevance_status=RelevanceStatus.UNCHECKED,
        )
        # 7. Target already screened as Relevant -> MUST BE EXCLUDED
        self.already_screened = Client.objects.create(
            company_name="Princeton",
            contact_person="Prof. Screened",
            email="screened@princeton.test",
            status=Client.Status.NOT_CONTACTED,
            relevance_status=RelevanceStatus.RELEVANT,
        )

    def test_get_screenable_targets_scope(self):
        """Verify strict target eligibility scope rules."""
        qs = get_screenable_targets()
        included_ids = set(qs.values_list("id", flat=True))

        # Unsent, Drafted, and Initial Sent (followup_stage=0) MUST be included
        self.assertIn(self.unsent.pk, included_ids)
        self.assertIn(self.drafted.pk, included_ids)
        self.assertIn(self.initial_sent.pk, included_ids)

        # Follow-up sent, Replied, Bounced, and already screened MUST be excluded
        self.assertNotIn(self.followup_sent.pk, included_ids)
        self.assertNotIn(self.replied.pk, included_ids)
        self.assertNotIn(self.bounced.pk, included_ids)
        self.assertNotIn(self.already_screened.pk, included_ids)

    def test_get_screenable_targets_with_selected_ids(self):
        """Verify explicit selected_ids restriction."""
        selected = [self.unsent.pk, self.initial_sent.pk]
        qs = get_screenable_targets(selected_ids=selected)
        included_ids = set(qs.values_list("id", flat=True))

        self.assertEqual(included_ids, set(selected))


class RelevancyScreenerServiceTests(TestCase):
    def setUp(self):
        self.profile = CandidateProfile.get_active_profile()
        self.profile.target_research_domains = "Operations Research, Simulation Modeling, Supply Chain, Applied ML"
        self.profile.target_exclusion_criteria = "Wet-lab biology, organic chemistry, clinical surgery"
        self.profile.save()

        self.relevant_target = Client.objects.create(
            company_name="Georgia Tech",
            contact_person="Dr. Alice Smith",
            industry="Industrial Engineering & Operations Research",
            email="asmith@gatech.test",
            recent_papers_or_products="Large-scale supply chain simulation optimization",
            keywords="Expert in stochastic discrete event modeling",
        )

        self.irrelevant_target = Client.objects.create(
            company_name="Johns Hopkins",
            contact_person="Dr. Bob Brown",
            industry="Department of Surgery & Wet-Lab Biology",
            email="bbrown@jhu.test",
            recent_papers_or_products="In-vivo molecular assays and organic synthesis",
            keywords="Clinical wet-lab experiments",
        )

    def test_heuristic_relevance_screening(self):
        """Test rule-based fallback screener when LLM is unavailable."""
        rel_result = _heuristic_fallback_evaluation(
            self.relevant_target,
            self.profile.target_research_domains,
            self.profile.target_exclusion_criteria,
        )
        self.assertTrue(rel_result["is_relevant"])
        self.assertIn("target sponsor criteria", rel_result["reason"].lower())

        irrel_result = _heuristic_fallback_evaluation(
            self.irrelevant_target,
            self.profile.target_research_domains,
            self.profile.target_exclusion_criteria,
        )
        self.assertFalse(irrel_result["is_relevant"])
        self.assertIn("exclusion", irrel_result["reason"].lower())

    @patch("outreach.tasks._new_gemini_client")
    def test_evaluate_target_relevance_with_vertex_llm(self, mock_new_client):
        """Test evaluate_target_relevance parses structured JSON output from Vertex AI."""
        mock_response = MagicMock()
        mock_response.text = json.dumps({
            "is_relevant": True,
            "reason": "Direct focus on stochastic discrete event simulation and supply chain optimization."
        })
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response
        mock_new_client.return_value = mock_client

        result = evaluate_target_relevance(self.relevant_target)
        self.assertTrue(result["is_relevant"])
        self.assertIn("stochastic discrete event simulation", result["reason"])

    @patch("outreach.tasks._new_gemini_client")
    def test_evaluate_target_relevance_irrelevant_vertex_llm(self, mock_new_client):
        """Test evaluate_target_relevance flags irrelevant professor with explanation."""
        mock_response = MagicMock()
        mock_response.text = json.dumps({
            "is_relevant": False,
            "reason": "Focuses on wet-lab molecular surgery, falling under exclusion criteria."
        })
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response
        mock_new_client.return_value = mock_client

        result = evaluate_target_relevance(self.irrelevant_target)
        self.assertFalse(result["is_relevant"])
        self.assertIn("wet-lab molecular surgery", result["reason"])

    @patch("outreach.tasks._new_gemini_client")
    def test_screen_batch_targets_multi_target_vertex_call(self, mock_new_client):
        """Test multi-target batch prompting evaluates professors in a single Vertex AI call."""
        mock_response = MagicMock()
        mock_response.text = json.dumps([
            {
                "target_id": self.relevant_target.pk,
                "is_relevant": True,
                "reason": "Operations research and simulation modeling alignment.",
            },
            {
                "target_id": self.irrelevant_target.pk,
                "is_relevant": False,
                "reason": "Wet-lab surgery falls under exclusion criteria.",
            },
        ])
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response
        mock_new_client.return_value = mock_client

        results = screen_batch_targets([self.relevant_target, self.irrelevant_target], profile=self.profile)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["status"], RelevanceStatus.RELEVANT)
        self.assertEqual(results[1]["status"], RelevanceStatus.IRRELEVANT)

        self.relevant_target.refresh_from_db()
        self.irrelevant_target.refresh_from_db()
        self.assertEqual(self.relevant_target.relevance_status, RelevanceStatus.RELEVANT)
        self.assertEqual(self.irrelevant_target.relevance_status, RelevanceStatus.IRRELEVANT)

    @patch("outreach.services.relevancy_screener.screen_batch_targets")
    def test_screen_targets_chunked_wrapper(self, mock_batch):
        """Test screen_targets chunks targets into batches and updates database."""
        mock_batch.return_value = [
            {"id": self.relevant_target.pk, "status": RelevanceStatus.RELEVANT, "reason": "OR alignment"},
            {"id": self.irrelevant_target.pk, "status": RelevanceStatus.IRRELEVANT, "reason": "Excluded biology"},
        ]

        result = screen_targets(target_ids=[self.relevant_target.pk, self.irrelevant_target.pk])
        self.assertEqual(result["total_screened"], 2)
        self.assertEqual(result["relevant_count"], 1)
        self.assertEqual(result["irrelevant_count"], 1)


class RelevancyViewsAndFilteringTests(TestCase):
    def setUp(self):
        self.http_client = TestClient()
        self.profile = CandidateProfile.get_active_profile()

        self.relevant = Client.objects.create(
            company_name="MIT",
            contact_person="Prof. Tim Smith",
            industry="Operations Research",
            email="tsmith@mit.test",
            relevance_status=RelevanceStatus.RELEVANT,
            relevance_reason="Matches OR and simulation modeling.",
        )
        self.irrelevant = Client.objects.create(
            company_name="Harvard Medical",
            contact_person="Prof. Jane Green",
            industry="Pure Biology",
            email="jgreen@harvard.test",
            relevance_status=RelevanceStatus.IRRELEVANT,
            relevance_reason="Pure biology wet lab.",
        )
        self.unchecked = Client.objects.create(
            company_name="Carnegie Mellon",
            contact_person="Prof. Carol White",
            industry="Machine Learning",
            email="cwhite@cmu.test",
            relevance_status=RelevanceStatus.UNCHECKED,
            relevance_reason="",
        )

    def test_profile_manager_saves_targeting_criteria(self):
        """Test updating target research domains and exclusions via Profile Manager."""
        url = reverse("outreach:profile_manager")
        response = self.http_client.post(url, {
            "action": "save_profile",
            "candidate_name": "Test Sender",
            "institution": "IIT Kharagpur",
            "cgpa": "8.85",
            "target_research_domains": "Quantum Computing, Quantum Information Science",
            "target_exclusion_criteria": "Non-computational chemistry, clinical medicine",
        })
        self.assertEqual(response.status_code, 302)

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.target_research_domains, "Quantum Computing, Quantum Information Science")
        self.assertEqual(self.profile.target_exclusion_criteria, "Non-computational chemistry, clinical medicine")

    def test_screen_relevance_init_api(self):
        """Test GET/POST /api/targets/screen-relevance/init/ queue metadata endpoint."""
        url = reverse("outreach:screen_relevance_init_api")
        response = self.http_client.post(
            url,
            data=json.dumps({}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["target_ids"], [self.unchecked.pk])

    @patch("outreach.services.relevancy_screener.screen_batch_targets")
    def test_screen_relevance_chunk_api(self, mock_batch):
        """Test POST /api/targets/screen-relevance/chunk/ chunk processing endpoint."""
        mock_batch.return_value = [
            {"id": self.unchecked.pk, "status": "RELEVANT", "reason": "Machine learning alignment."}
        ]

        url = reverse("outreach:screen_relevance_chunk_api")
        payload = {"target_ids": [self.unchecked.pk]}
        response = self.http_client.post(
            url,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["processed"], 1)
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["status"], "RELEVANT")

    @patch("outreach.services.relevancy_screener.screen_targets")
    def test_screen_relevance_api_endpoint(self, mock_screen):
        """Test POST /api/targets/screen-relevance/ legacy endpoint."""
        mock_screen.return_value = {
            "status": "success",
            "total_screened": 1,
            "relevant_count": 1,
            "irrelevant_count": 0,
            "details": [],
        }

        url = reverse("outreach:screen_relevance_api")
        payload = {"target_ids": [self.unchecked.pk]}
        response = self.http_client.post(
            url,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["total_screened"], 1)

    def test_dashboard_relevance_filtering(self):
        """Test filtering contacts on the dashboard by relevance pill."""
        url = reverse("outreach:dashboard")

        # Test Irrelevant Filter
        response = self.http_client.get(url, {"relevance": "IRRELEVANT"})
        self.assertEqual(response.status_code, 200)
        contacts = response.context["clients"]
        contact_ids = [c.pk for c in contacts]
        self.assertIn(self.irrelevant.pk, contact_ids)
        self.assertNotIn(self.relevant.pk, contact_ids)
        self.assertNotIn(self.unchecked.pk, contact_ids)

        # Test Relevant Filter
        response = self.http_client.get(url, {"relevance": "RELEVANT"})
        self.assertEqual(response.status_code, 200)
        contacts = response.context["clients"]
        contact_ids = [c.pk for c in contacts]
        self.assertIn(self.relevant.pk, contact_ids)
        self.assertNotIn(self.irrelevant.pk, contact_ids)

        # Verify Dashboard stats contain relevancy counts
        stats = response.context["dashboard_stats"]
        self.assertEqual(stats["irrelevant_count"], 1)
        self.assertEqual(stats["relevant_count"], 1)
        self.assertEqual(stats["unchecked_count"], 1)

    def test_purge_irrelevant_targets_safety(self):
        """Test purge_irrelevant_targets ONLY removes IRRELEVANT contacts."""
        url = reverse("outreach:purge_irrelevant_targets")
        response = self.http_client.post(
            url,
            data=json.dumps({"confirm": "DELETE"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["deleted_count"], 1)

        # Verify irrelevant target is deleted
        self.assertFalse(Client.objects.filter(pk=self.irrelevant.pk).exists())

        # CRITICAL SAFETY CHECK: Ensure relevant and unchecked targets REMAIN INTACT
        self.assertTrue(Client.objects.filter(pk=self.relevant.pk).exists())
        self.assertTrue(Client.objects.filter(pk=self.unchecked.pk).exists())

    def test_dashboard_csrf_and_relevancy_modal_script(self):
        """Test dashboard page renders getCookie, getCsrfToken, meta csrf-token, and robust error handlers."""
        url = reverse("outreach:dashboard")
        response = self.http_client.get(url)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")

        # 1. Verify Django official getCookie helper exists in script
        self.assertIn("function getCookie(name)", content)

        # 2. Verify getCsrfToken helper exists with multi-source fallback
        self.assertIn("function getCsrfToken()", content)
        self.assertIn("getCookie('csrftoken')", content)
        self.assertIn('input[name="csrfmiddlewaretoken"]', content)
        self.assertIn('meta[name="csrf-token"]', content)

        # 3. Verify base template meta csrf-token tag is rendered
        self.assertIn('<meta name="csrf-token"', content)

        # 4. Verify fetch in startRelevanceScreening passes getCsrfToken()
        self.assertIn("'X-CSRFToken': getCsrfToken()", content)

        # 5. Verify error block ensures closeBtn unhidden and spinner hidden
        self.assertIn("closeBtn.classList.remove('hidden')", content)
        self.assertIn("spinner.classList.add('d-none')", content)

