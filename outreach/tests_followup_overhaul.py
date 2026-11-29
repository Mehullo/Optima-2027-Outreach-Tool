import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.test.utils import override_settings
from django.urls import reverse
from django.utils import timezone

from .models import CampaignRun, Client, OutboundEmail
from .prompt_registry import (
    get_active_followup_prompt,
    get_active_prompts,
    load_saved_prompts,
    save_prompt_to_disk,
)
from .tasks import (
    _generate_followup_result,
    _send_single_email,
    _static_followup_result,
    send_followups,
)


@override_settings(
    CELERY_TASK_ALWAYS_EAGER=True,
    OUTREACH_BATCH_DELAY_SECONDS=0,
    EMAIL_HOST_USER="test.sender@optima-example.org",
    EMAIL_HOST_PASSWORD="mock-app-password",
    ALLOW_STATIC_EMAIL_FALLBACK=True,
)
class FollowupEngineOverhaulTests(TestCase):
    def setUp(self):
        self.academic_client = Client.objects.create(
            company_name="Stanford Artificial Intelligence Laboratory",
            contact_person="Prof. Percy Liang",
            email="pliang@cs.stanford.test",
            target_type=Client.TargetType.ACADEMIC,
            industry="Natural Language Processing",
            draft_subject="Research Internship Inquiry: NLP & Foundation Models | Test Sender, IIT Kharagpur",
            last_message_id="<orig-12345@optima-example.org>",
            status=Client.Status.INITIAL_SENT,
            followup_stage=Client.FollowupStage.INITIAL,
            followup_count=0,
            last_contacted_at=timezone.now() - timedelta(days=4),
            next_followup_due_at=timezone.now() - timedelta(days=1),
        )

        self.industry_client = Client.objects.create(
            company_name="Modal Labs",
            contact_person="Erik Bernhardsson",
            email="erik@modal.test",
            target_type=Client.TargetType.INDUSTRY,
            industry="Cloud & AI Infrastructure",
            draft_subject="Internship Inquiry — Engineering & Product for Modal Labs",
            last_message_id="<startup-orig-999@optima-example.org>",
            status=Client.Status.INITIAL_SENT,
            followup_stage=Client.FollowupStage.INITIAL,
            followup_count=0,
            last_contacted_at=timezone.now() - timedelta(days=4),
            next_followup_due_at=timezone.now() - timedelta(days=1),
        )

    def test_client_model_stages_and_dynamic_due_dates(self):
        c = self.academic_client
        now = timezone.now()

        # Initial state: Stage 0 (Initial) -> Next is Stage 1 (3 Days)
        self.assertEqual(c.followup_stage, Client.FollowupStage.INITIAL)
        self.assertEqual(c.next_target_stage, 1)
        self.assertIn("Follow-up 1", c.next_stage_label)

        # Stage 0 -> 1: due in 3 days
        due_stage_1 = c.compute_next_due_date(Client.FollowupStage.INITIAL, reference_time=now)
        self.assertEqual(due_stage_1.date(), (now + timedelta(days=3)).date())

        # Stage 1 -> 2: due in 5 days
        due_stage_2 = c.compute_next_due_date(Client.FollowupStage.STAGE_1, reference_time=now)
        self.assertEqual(due_stage_2.date(), (now + timedelta(days=5)).date())

        # Stage 2 -> 3: due in 9 days
        due_stage_3 = c.compute_next_due_date(Client.FollowupStage.STAGE_2, reference_time=now)
        self.assertEqual(due_stage_3.date(), (now + timedelta(days=9)).date())

        # Stage 3 -> 4: None (Completed)
        due_stage_4 = c.compute_next_due_date(Client.FollowupStage.STAGE_3, reference_time=now)
        self.assertIsNone(due_stage_4)

    def test_client_is_followup_due_conditions(self):
        c = self.academic_client
        self.assertTrue(c.is_followup_due)

        # Replying marks it not due
        c.has_replied = True
        self.assertFalse(c.is_followup_due)
        c.has_replied = False

        # Archived/Rejected marks it not due
        c.status = Client.Status.ARCHIVED
        self.assertFalse(c.is_followup_due)
        c.status = Client.Status.INITIAL_SENT

        # Completed stage (4) marks it not due
        c.followup_stage = Client.FollowupStage.COMPLETED
        self.assertFalse(c.is_followup_due)

    def test_prompt_registry_multi_tier_followups(self):
        for stage in [1, 2, 3]:
            academic_prompt = get_active_followup_prompt(stage, track="Academic")
            self.assertIn("system_prompt", academic_prompt)
            self.assertIn("user_prompt", academic_prompt)
            self.assertIn("Dear Professor", academic_prompt["user_prompt"])
            if stage == 1:
                self.assertIn("{{CV_DRIVE_URL}}", academic_prompt["user_prompt"])

            industry_prompt = get_active_followup_prompt(stage, track="Industry")
            self.assertIn("Hi {{first_name}}", industry_prompt["user_prompt"])

    def test_prompt_studio_stage_navigation_and_saving(self):
        # 1. GET Prompt Studio with stage=1
        resp = self.client.get(reverse("outreach:prompt_studio") + "?track=Academic&stage=1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["stage"], 1)
        self.assertContains(resp, "Follow-up 1 (3 Days)")

        # 2. POST save_prompt for stage=2
        saved_sys = "Custom Followup 2 System Prompt for testing."
        saved_user = "Dear Professor {{recipient_name}},\nCustom Stage 2 nudge template."
        save_resp = self.client.post(
            reverse("outreach:prompt_studio"),
            {
                "action": "save_prompt",
                "stage": 2,
                "target_type": "Academic",
                "company_name": "Stanford AI Lab",
                "contact_person": "Prof. Percy Liang",
                "title": "Professor",
                "industry": "NLP",
                "recent_papers_or_products": "HELM",
                "system_prompt": saved_sys,
                "user_prompt": saved_user,
            },
        )
        self.assertRedirects(save_resp, reverse("outreach:prompt_studio") + "?track=Academic&stage=2")

        # 3. GET stage=2 reflects the saved templates
        get_resp = self.client.get(reverse("outreach:prompt_studio") + "?track=Academic&stage=2")
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "Custom Followup 2 System Prompt for testing.")
        self.assertContains(get_resp, "Custom Stage 2 nudge template.")

    def test_followup_generation_subject_threading_and_body(self):
        sender_profile = {
            "mailbox_email": "test.sender@optima-example.org",
            "sender_name": "Test Sender",
            "sender_role": "B.Tech Undergraduate, IIT Kharagpur",
        }

        # Stage 1 static result
        result = _static_followup_result(self.academic_client, 1, sender_profile)
        self.assertTrue(result.subject.startswith("Re: "))
        self.assertFalse(result.subject.startswith("Re: Re:"))
        self.assertIn("Dear Professor Liang,", result.body)
        self.assertIn("drive.google.com", result.body)

        # Word count constraint check: ultra-concise
        words = result.body.split()
        self.assertLessEqual(len(words), 90)

    @patch("outreach.tasks._generate_content_with_retry")
    @patch("outreach.tasks._send_single_email")
    def test_send_followups_threading_headers_and_state_progression(self, mock_send, mock_ai):
        mock_send.return_value = (True, "Sent")
        mock_response = MagicMock()
        mock_response.text = json.dumps({
            "subject": "Re: Research Internship Inquiry: NLP & Foundation Models | Test Sender, IIT Kharagpur",
            "body": "Dear Professor Liang,\n\nFollowing up briefly on my earlier email regarding remote research opportunities. My CV is [here](https://drive.google.com/test).\n\nSincerely,\nTest Sender",
        })
        mock_ai.return_value = mock_response

        # Create OutboundEmail record for the initial email with a message_id
        OutboundEmail.objects.create(
            client=self.academic_client,
            recipient=self.academic_client.email,
            subject=self.academic_client.draft_subject,
            body="Initial pitch body...",
            message_id="<orig-12345@optima-example.org>",
            generation_mode=OutboundEmail.GenerationMode.STATIC_TEMPLATE,
            status=OutboundEmail.DeliveryStatus.SENT,
            idempotency_key=f"initial:{self.academic_client.pk}",
            sent_at=self.academic_client.last_contacted_at,
        )

        # --- 1. Dispatch Follow-up 1 (Day 3) ---
        res1 = send_followups(client_ids=[self.academic_client.pk], force_due=True)
        self.assertEqual(res1["sent"], 1)

        # Verify threading headers passed to SMTP
        self.assertTrue(mock_send.called)
        _, kwargs = mock_send.call_args
        self.assertEqual(kwargs["in_reply_to"], "<orig-12345@optima-example.org>")
        self.assertEqual(kwargs["references"], "<orig-12345@optima-example.org>")
        self.assertTrue(kwargs["subject"].startswith("Re: "))

        # Verify DB state after Follow-up 1
        self.academic_client.refresh_from_db()
        self.assertEqual(self.academic_client.followup_stage, 1)
        self.assertEqual(self.academic_client.followup_count, 1)
        self.assertEqual(self.academic_client.status, Client.Status.FOLLOWUP_SENT)
        self.assertIsNotNone(self.academic_client.next_followup_due_at)
        # Next is due in 5 days
        expected_stage_2_due = self.academic_client.last_contacted_at + timedelta(days=5)
        self.assertEqual(self.academic_client.next_followup_due_at.date(), expected_stage_2_due.date())

        # --- 2. Dispatch Follow-up 2 (5 Days) ---
        mock_send.reset_mock()
        res2 = send_followups(client_ids=[self.academic_client.pk], force_due=True)
        self.assertEqual(res2["sent"], 1)

        self.academic_client.refresh_from_db()
        self.assertEqual(self.academic_client.followup_stage, 2)
        self.assertEqual(self.academic_client.followup_count, 2)
        # Next is due in 9 days
        expected_stage_3_due = self.academic_client.last_contacted_at + timedelta(days=9)
        self.assertEqual(self.academic_client.next_followup_due_at.date(), expected_stage_3_due.date())

        # --- 3. Dispatch Follow-up 3 (Day 14 - Final sign-off) ---
        mock_send.reset_mock()
        res3 = send_followups(client_ids=[self.academic_client.pk], force_due=True)
        self.assertEqual(res3["sent"], 1)

        self.academic_client.refresh_from_db()
        self.assertEqual(self.academic_client.followup_stage, Client.FollowupStage.COMPLETED)
        self.assertEqual(self.academic_client.followup_count, 3)
        self.assertIsNone(self.academic_client.next_followup_due_at)
        self.assertEqual(self.academic_client.status, Client.Status.ARCHIVED)
        self.assertFalse(self.academic_client.is_followup_due)

    @patch("outreach.views.send_followups_task.delay")
    def test_followup_queue_ui_modal_and_batch_dispatch(self, mock_task):
        # 1. GET Follow-up Queue view
        resp = self.client.get(reverse("outreach:followup_queue"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["due_count"], 2)  # both clients are due
        self.assertContains(resp, "⚡ Send All Due Follow-ups (2)")
        self.assertContains(resp, "confirmBatchModal")
        self.assertContains(resp, "Ready to send 2 follow-ups:")

        # 2. POST to trigger one-click batch follow-up dispatch
        post_resp = self.client.post(reverse("outreach:followup_queue"))
        self.assertEqual(post_resp.status_code, 302)
        self.assertTrue(mock_task.called)
        _, kwargs = mock_task.call_args
        self.assertEqual(len(kwargs["client_ids"]), 2)

    def test_calendar_day_boundary_ignores_send_hour(self):
        """
        Email sent late at night 3 calendar days ago (e.g. ~57.5h ago) MUST be due
        in the morning, while an email sent 2 calendar days ago MUST NOT be due.
        """
        from datetime import datetime
        from .models import get_calendar_days_since_last_contact
        from .views import get_due_followups

        local_tz = timezone.get_current_timezone()
        # Simulate Thursday 09:00 AM local time
        thursday_morning = timezone.make_aware(datetime(2026, 11, 12, 9, 0, 0), local_tz)
        # Monday 11:30 PM local time (57.5 hours earlier, but 3 calendar days!)
        monday_night = timezone.make_aware(datetime(2026, 11, 9, 23, 30, 0), local_tz)
        # Tuesday 12:01 AM local time (2 calendar days earlier)
        tuesday_early = timezone.make_aware(datetime(2026, 11, 10, 0, 1, 0), local_tz)

        c_due = Client.objects.create(
            company_name="ETH Zurich",
            contact_person="Prof. Late Night",
            email="latenight@ethz.test",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.INITIAL_SENT,
            followup_stage=Client.FollowupStage.INITIAL,
            followup_count=0,
            last_contacted_at=monday_night,
            next_followup_due_at=monday_night + timedelta(days=3),
        )
        c_not_due = Client.objects.create(
            company_name="EPFL",
            contact_person="Prof. Two Days",
            email="twodays@epfl.test",
            target_type=Client.TargetType.ACADEMIC,
            status=Client.Status.INITIAL_SENT,
            followup_stage=Client.FollowupStage.INITIAL,
            followup_count=0,
            last_contacted_at=tuesday_early,
            next_followup_due_at=tuesday_early + timedelta(days=3),
        )

        with patch("django.utils.timezone.now", return_value=thursday_morning):
            self.assertEqual(get_calendar_days_since_last_contact(c_due), 3)
            self.assertTrue(c_due.is_followup_due)

            self.assertEqual(get_calendar_days_since_last_contact(c_not_due), 2)
            self.assertFalse(c_not_due.is_followup_due)

            due_pks = {c.pk for c in get_due_followups()}
            self.assertIn(c_due.pk, due_pks)
            self.assertNotIn(c_not_due.pk, due_pks)

            resp = self.client.get(reverse("outreach:followup_queue"))
            self.assertEqual(resp.status_code, 200)
            elapsed_by_pk = {c.pk: c.days_elapsed for c in resp.context["candidates"]}
            self.assertEqual(elapsed_by_pk[c_due.pk], 3)
            self.assertEqual(elapsed_by_pk[c_not_due.pk], 2)
