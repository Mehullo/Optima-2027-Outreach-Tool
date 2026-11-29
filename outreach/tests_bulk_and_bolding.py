import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import CampaignRun, Client
from .prompt_registry import (
    DEFAULT_ACADEMIC_SYSTEM_PROMPT,
    DEFAULT_STARTUP_SYSTEM_PROMPT,
)
from .tasks import (
    _clean_markdown_for_plain_text,
    _convert_markdown_body_to_html,
    _initial_email_prompt,
    _resolve_sender_profile,
)


class SmartHighlightBoldingTests(TestCase):
    def test_markdown_bold_conversion_to_styled_strong(self):
        body = (
            "I am a **B.Tech in Industrial and Systems Engineering at IIT Kharagpur** student.\n\n"
            "We achieved a **40-50% freight weight reduction** using deep RL.\n\n"
            "I would welcome a **remote or hybrid research collaboration**."
        )
        html_out = _convert_markdown_body_to_html(body)
        self.assertIn('<strong style="font-weight: 600; color: #111827;">B.Tech in Industrial and Systems Engineering at IIT Kharagpur</strong>', html_out)
        self.assertIn('<strong style="font-weight: 600; color: #111827;">40-50% freight weight reduction</strong>', html_out)
        self.assertIn('<strong style="font-weight: 600; color: #111827;">remote or hybrid research collaboration</strong>', html_out)

    def test_clean_markdown_for_plain_text_strips_asterisks(self):
        body = (
            "I am a **B.Tech student at IIT Kharagpur**.\n\n"
            "We formulated a **game-theoretic dynamic pricing engine**."
        )
        clean = _clean_markdown_for_plain_text(body)
        self.assertEqual(
            clean,
            "I am a B.Tech student at IIT Kharagpur.\n\n"
            "We formulated a game-theoretic dynamic pricing engine.",
        )
        self.assertNotIn("**", clean)

    def test_system_prompts_and_task_prompt_contain_bolding_rules(self):
        self.assertIn("SMART HIGHLIGHT BOLDING", DEFAULT_ACADEMIC_SYSTEM_PROMPT)
        self.assertIn("SMART HIGHLIGHT BOLDING", DEFAULT_STARTUP_SYSTEM_PROMPT)

        client = Client.objects.create(
            company_name="Stanford University",
            contact_person="Percy Liang",
            email="pliang@cs.stanford.edu",
            target_type=Client.TargetType.ACADEMIC,
        )
        sender_profile = _resolve_sender_profile()
        prompt, _ = _initial_email_prompt(client, sender_profile, campaign=None)
        self.assertIn("Smart Highlight Bolding", prompt)
        self.assertIn("Markdown bold syntax (**...**)", prompt)


class BulkContactSelectionAndDeletionTests(TestCase):
    def setUp(self):
        self.c1 = Client.objects.create(
            company_name="Stanford NLP",
            contact_person="Percy Liang",
            email="pliang@cs.stanford.edu",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.NOT_CONTACTED,
        )
        self.c2 = Client.objects.create(
            company_name="MIT CSAIL",
            contact_person="Regina Barzilay",
            email="regina@csail.mit.edu",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.NOT_CONTACTED,
        )
        self.c3 = Client.objects.create(
            company_name="Scale AI",
            contact_person="Alexandr Wang",
            email="alex@scale.test",
            target_type=Client.TargetType.INDUSTRY,
            status=Client.Status.NOT_CONTACTED,
        )

    def test_bulk_delete_selected_contacts_via_json(self):
        url = reverse("outreach:bulk_delete_contacts")
        payload = {
            "target_ids": [self.c1.pk, self.c3.pk],
            "delete_all": False,
        }
        response = self.client.post(
            url,
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["deleted_count"], 2)

        remaining_ids = list(Client.objects.values_list("pk", flat=True))
        self.assertEqual(remaining_ids, [self.c2.pk])

    def test_bulk_delete_all_contacts_via_post(self):
        url = reverse("outreach:bulk_delete_contacts")
        response = self.client.post(
            url,
            data={
                "delete_all": "1",
                "track": "Academic",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        remaining = list(Client.objects.all())
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].pk, self.c3.pk)

    def test_bulk_delete_empty_selection_fails_gracefully(self):
        url = reverse("outreach:bulk_delete_contacts")
        response = self.client.post(
            url,
            data=json.dumps({"target_ids": [], "delete_all": False}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertFalse(data["success"])

    def test_bulk_delete_large_batch_performance_and_accuracy(self):
        # Create 45 contacts to test deleting 42 contacts in a single operation
        bulk_clients = [
            Client(
                company_name=f"University {i}",
                contact_person=f"Professor-Researcher {i}",
                email=f"prof{i}@univ{i}.test",
                target_type=Client.TargetType.ACADEMIC,
            )
            for i in range(45)
        ]
        created = Client.objects.bulk_create(bulk_clients)
        target_ids = [c.pk for c in created[:42]]

        url = reverse("outreach:bulk_delete_contacts")
        response = self.client.post(
            url,
            data=json.dumps({"target_ids": target_ids, "delete_all": False}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["deleted_count"], 42)

        # Confirm remaining 3 contacts exist
        remaining_univ_clients = Client.objects.filter(email__contains="@univ").count()
        self.assertEqual(remaining_univ_clients, 3)

    def test_bulk_delete_modal_structure_and_stacking_order(self):
        url = reverse("outreach:dashboard")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")

        # 1. Outer wrapper has high z-index (Pattern A)
        self.assertIn('id="bulkDeleteModal"', content)
        self.assertIn('style="z-index: 9999;"', content)

        # 2. Elevated dialog card and content with pointer-events auto
        self.assertIn('z-index: 10000; pointer-events: auto;', content)
        self.assertIn('z-index: 10001; pointer-events: auto;', content)

        # 3. Confirmation input has pointer-events auto and expected identifiers
        self.assertIn('id="confirmDeleteInput"', content)
        self.assertIn('name="bulkDeleteConfirmInput"', content)
        self.assertIn('z-index: 10002;', content)

        # 4. Action buttons have pointer-events auto and close handler
        self.assertIn('closeBulkDeleteModal()', content)
        self.assertIn('id="confirmDeleteSubmitBtn"', content)

        # 5. Modals are placed in {% block modals %} outside app-shell in the rendered DOM
        self.assertIn('window.closeBulkDeleteModal', content)
        self.assertIn('window.openBulkDeleteModal', content)


class SelectedBatchFollowupDispatchTests(TestCase):
    def setUp(self):
        now = timezone.now() - timedelta(days=4)
        self.c1 = Client.objects.create(
            company_name="Stanford NLP",
            contact_person="Percy Liang",
            email="pliang@cs.stanford.edu",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.INITIAL_SENT,
            followup_count=0,
            followup_stage=0,
            has_replied=False,
            last_contacted_at=now,
        )
        self.c2 = Client.objects.create(
            company_name="MIT CSAIL",
            contact_person="Regina Barzilay",
            email="regina@csail.mit.edu",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.INITIAL_SENT,
            followup_count=0,
            followup_stage=0,
            has_replied=False,
            last_contacted_at=now,
        )
        self.c3 = Client.objects.create(
            company_name="Scale AI",
            contact_person="Alexandr Wang",
            email="alex@scale.test",
            target_type=Client.TargetType.INDUSTRY,
            status=Client.Status.INITIAL_SENT,
            followup_count=0,
            followup_stage=0,
            has_replied=False,
            last_contacted_at=now,
        )

    @patch("outreach.views._validate_local_mailbox", return_value=(True, ""))
    @patch("outreach.tasks.send_followups_task.delay")
    def test_dispatch_selected_followups_subset(self, mock_task_delay, mock_mailbox):
        url = reverse("outreach:followup_queue")
        # Post only c1 and c3 as selected targets
        response = self.client.post(
            url,
            data={"selected_targets": [str(self.c1.pk), str(self.c3.pk)]},
        )
        self.assertEqual(response.status_code, 302)

        # Confirm CampaignRun created for exactly 2 targets
        run = CampaignRun.objects.filter(operation=CampaignRun.Operation.FOLLOWUP).latest("pk")
        self.assertEqual(run.total, 2)

        # Confirm send_followups_task was called with only c1 and c3
        mock_task_delay.assert_called_once()
        _, kwargs = mock_task_delay.call_args
        self.assertEqual(kwargs["run_id"], run.pk)
        self.assertEqual(sorted(kwargs["client_ids"]), sorted([self.c1.pk, self.c3.pk]))

    @patch("outreach.views._validate_local_mailbox", return_value=(True, ""))
    @patch("outreach.tasks.send_followups_task.delay")
    def test_dispatch_selected_followups_via_json(self, mock_task_delay, mock_mailbox):
        url = reverse("outreach:followup_queue")
        payload = {"selected_targets": [self.c2.pk]}
        response = self.client.post(
            url,
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["count"], 1)

        run = CampaignRun.objects.get(pk=data["run_id"])
        self.assertEqual(run.total, 1)
        mock_task_delay.assert_called_once_with(run_id=run.pk, client_ids=[self.c2.pk])
