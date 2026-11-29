#!/usr/bin/env python
"""
Phase 6 & Phase 7: End-to-End Dry Run & Cold-Start Smoke Verification Script.

Simulates the complete Internship Outreach AI workflow in an isolated rollback
transaction (so your live database and real SMTP inbox are never polluted, while
Google Cloud Vertex AI via ADC is exercised end-to-end):

1. Cold-Start & Environment Verification:
   - Verifies Django settings, SQLite database, Eager Celery mode, and Vertex AI ADC.
2. Step 1 — Scrape / Contact Import (`.csv`):
   - Parses `data/sample_targets.csv` (1 Academic Professor + 1 Industry Startup CTO)
     through the exact UI import pipeline (`_parse_apollo_csv` & `import_contacts`).
3. Step 2 — Candidate Profile & Tier 1 Snippet Matching:
   - Loads `data/candidate_profile.json` (`core_bio` + domain-tagged project snippets)
     and matches the top 2 snippets for the Academic target and the Industry target.
4. Step 3 — Live Prompt Studio Customization & Real-Time Vertex AI Test:
   - Simulates editing the system/user prompt in `/prompt-studio/` via Django Test
     Client POST and verifies live Vertex AI ADC response, token metrics, and latency.
5. Step 4 — AI Draft Generation & Preview (`DRAFT_GENERATED`):
   - Triggers `/client/<pk>/generate-draft/` for both targets via live Vertex AI ADC,
     verifying `draft_subject`, `draft_body`, and `Client.Status.DRAFT_GENERATED`.
6. Step 5 — Initial Outreach Send & State Update (`INITIAL_SENT`):
   - Runs `send_automated_pings` with SMTP mocked, verifying `OutboundEmail` audit
     log, `ActionLog` entry, and state transition `DRAFT_GENERATED -> INITIAL_SENT`.
7. Step 6 — Manual Follow-Up Queue & State Update (`FOLLOWUP_READY -> FOLLOWUP_SENT`):
   - Simulates 4 days elapsed (`is_followup_due == True`), inspects `/followup-queue/`,
     triggers manual `/client/<pk>/send-followup/`, and verifies Vertex AI follow-up
     generation, `In-Reply-To` threading, `followup_count == 1`, and `FOLLOWUP_SENT`.

Usage:
    python scripts/dry_run_pipeline.py
"""

from __future__ import annotations

import os
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
load_dotenv(BASE_DIR / ".env", override=False)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "cns_app.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.core.files.uploadedfile import SimpleUploadedFile  # noqa: E402
from django.db import transaction  # noqa: E402
from django.test import Client as DjangoTestClient  # noqa: E402
from django.test.utils import setup_test_environment  # noqa: E402
from django.urls import reverse  # noqa: E402
from django.utils import timezone  # noqa: E402

from outreach.context_engine import (  # noqa: E402
    build_tier1_candidate_context,
    load_candidate_profile,
)
from outreach.models import (  # noqa: E402
    ActionLog,
    CampaignRun,
    Client,
    OutboundEmail,
)
from outreach.prompt_registry import (  # noqa: E402
    DEFAULT_ACADEMIC_SYSTEM_PROMPT,
    DEFAULT_ACADEMIC_USER_TEMPLATE,
)
from outreach.tasks import get_local_mailbox, send_automated_pings  # noqa: E402


class _RollbackDryRun(Exception):
    """Internal exception used to cleanly roll back dry-run DB records."""


def run_dry_run() -> int:
    setup_test_environment()
    print("=" * 78)
    print("INTERNSHIP OUTREACH AI - END-TO-END DRY RUN & COLD-START SMOKE TEST")
    print("=" * 78)

    # 1. Verify Environment & ADC Configuration
    project = getattr(settings, "GOOGLE_CLOUD_PROJECT", "")
    location = getattr(settings, "GOOGLE_CLOUD_LOCATION", "us-central1")
    model = getattr(settings, "GEMINI_MODEL", "gemini-2.5-flash")
    eager = getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False)

    print("\n[Stage 0] Environment & Local-First Configuration Check")
    print(f"  - Google Cloud Project  : {project or '<NOT SET>'}")
    print(f"  - Google Cloud Location : {location}")
    print(f"  - Gemini Model          : {model}")
    print(f"  - Celery Eager Mode     : {eager} (Zero background daemons)")
    if not project:
        print("[FAIL] GOOGLE_CLOUD_PROJECT is not set in .env.")
        return 1
    if not eager:
        print("[FAIL] CELERY_TASK_ALWAYS_EAGER must be True for local-first execution.")
        return 1

    profile = load_candidate_profile()
    if not profile:
        print("[FAIL] Candidate profile (data/candidate_profile.json) not found.")
        return 1
    print(
        f"  - Candidate Profile     : {profile.get('candidate_name')} "
        f"({len(profile.get('snippets', []))} tagged snippets loaded)"
    )

    try:
        with transaction.atomic():
            # Temporarily archive any pre-existing contacts inside the rollback transaction
            # so the dry-run tests strictly the 2 sample targets.
            Client.objects.all().update(status=Client.Status.ARCHIVED)

            # Configure local single-user mailbox without creating or logging into user profiles
            local_mailbox = get_local_mailbox()
            local_mailbox.sender_name = "Arjun Sharma"
            local_mailbox.sender_role = "B.Tech CSE Undergraduate, IIT Kharagpur"
            local_mailbox.mailbox_email = "arjun.dryrun@example.test"
            local_mailbox.mailbox_app_password = "abcd1234efgh5678"
            local_mailbox.save()

            web = DjangoTestClient(HTTP_HOST="localhost")

            # ------------------------------------------------------------------
            # Stage 1: Scrape / Contact Import via CSV Upload
            # ------------------------------------------------------------------
            print("\n[Stage 1] Target Import / Scrape Simulation (CSV Upload -> Database)")
            sample_csv_path = BASE_DIR / "data" / "sample_targets.csv"
            csv_bytes = sample_csv_path.read_bytes()
            uploaded_file = SimpleUploadedFile(
                "sample_targets.csv", csv_bytes, content_type="text/csv"
            )
            resp = web.post(
                reverse("outreach:import_contacts"),
                {
                    "csv_file": uploaded_file,
                    "target_type": Client.TargetType.ACADEMIC,
                    "skip_unverified": False,
                },
                follow=True,
            )
            assert resp.status_code == 200, f"Import failed with HTTP {resp.status_code}"

            prof_client = Client.objects.get(email="rostova@example.test")
            cto_client = Client.objects.get(email="vikram@example.test")
            # Set CTO target_type to Industry
            cto_client.target_type = Client.TargetType.INDUSTRY
            cto_client.research_lab = "Core Ledger Systems"
            cto_client.recent_papers_or_products = "High-throughput Kafka & Go settlement engine"
            cto_client.save()

            prof_client.research_lab = "Autonomous Vision & Robotics Group"
            prof_client.recent_papers_or_products = "Real-Time 3D Gaussian Splatting for Mobile Robotics (CVPR)"
            prof_client.save()

            print(
                f"  [OK] Imported Academic Target : {prof_client.contact_person} "
                f"({prof_client.company_name}) | Status: {prof_client.status}"
            )
            print(
                f"  [OK] Imported Industry Target : {cto_client.contact_person} "
                f"({cto_client.company_name}) | Status: {cto_client.status}"
            )

            # ------------------------------------------------------------------
            # Stage 2: Tier 1 Candidate Context Snippet Matching
            # ------------------------------------------------------------------
            print("\n[Stage 2] Tier 1 Candidate Context Snippet Matching (Low-Token Engine)")
            prof_tier1 = build_tier1_candidate_context(
                {
                    "name": prof_client.contact_person,
                    "title": prof_client.title,
                    "company": prof_client.company_name,
                    "industry": prof_client.industry,
                    "keywords": prof_client.keywords,
                },
                profile=profile,
                top_k=2,
            )
            cto_tier1 = build_tier1_candidate_context(
                {
                    "name": cto_client.contact_person,
                    "title": cto_client.title,
                    "company": cto_client.company_name,
                    "industry": cto_client.industry,
                    "keywords": cto_client.keywords,
                },
                profile=profile,
                top_k=2,
            )
            prof_snips = [s["title"] for s in prof_tier1["selected_snippets"]]
            cto_snips = [s["title"] for s in cto_tier1["selected_snippets"]]
            print(
                f"  [OK] Academic Matched Snippets (~{prof_tier1['estimated_tokens']} tokens): {prof_snips}"
            )
            print(
                f"  [OK] Industry Matched Snippets (~{cto_tier1['estimated_tokens']} tokens): {cto_snips}"
            )
            assert len(prof_snips) == 2 and len(cto_snips) == 2

            # ------------------------------------------------------------------
            # Stage 3: Live Prompt Studio Edit & Real-Time Vertex AI Test
            # ------------------------------------------------------------------
            print("\n[Stage 3] Live Prompt Studio UI Edit & Vertex AI ADC Test (/prompt-studio/)")
            custom_system_prompt = (
                DEFAULT_ACADEMIC_SYSTEM_PROMPT
                + " Always mention availability for a Summer 2027 research internship."
            )
            ps_resp = web.post(
                reverse("outreach:prompt_studio"),
                {
                    "target_type": "Academic",
                    "system_prompt": custom_system_prompt,
                    "user_prompt": DEFAULT_ACADEMIC_USER_TEMPLATE,
                    "contact_person": prof_client.contact_person,
                    "title": prof_client.title,
                    "company_name": prof_client.company_name,
                    "industry": prof_client.industry,
                    "recent_papers_or_products": prof_client.recent_papers_or_products,
                },
            )
            assert ps_resp.status_code == 200
            ps_result = ps_resp.context["test_result"]
            assert ps_result is not None, "Prompt Studio did not return test_result"
            print(f"  [OK] Prompt Studio Status  : {ps_result['status']}")
            print(
                f"  [OK] Token Metrics         : prompt={ps_result['prompt_tokens']}, "
                f"output={ps_result['response_tokens']}, total={ps_result['total_tokens']} "
                f"({ps_result['duration']}s)"
            )
            print(f"  [OK] Preview Subject       : {ps_result['subject']}")
            assert ps_result["subject"] and ps_result["body"]

            # ------------------------------------------------------------------
            # Stage 4: Draft Generation & Preview (NOT_CONTACTED -> DRAFT_GENERATED)
            # ------------------------------------------------------------------
            print("\n[Stage 4] AI Draft Generation & Preview (/client/<pk>/generate-draft/)")
            for target in (prof_client, cto_client):
                d_resp = web.post(
                    reverse("outreach:generate_draft", args=[target.pk]),
                    follow=True,
                )
                assert d_resp.status_code == 200
                target.refresh_from_db()
                assert (
                    target.status == Client.Status.DRAFT_GENERATED
                ), f"Expected DRAFT_GENERATED, got {target.status}"
                assert target.draft_subject.strip() and target.draft_body.strip()
                body_preview = " ".join(target.draft_body.splitlines()[:2])[:110]
                print(
                    f"  [OK] {target.target_type} Draft ({target.contact_person}):\n"
                    f"       State   : {target.status}\n"
                    f"       Subject : {target.draft_subject}\n"
                    f"       Preview : {body_preview}..."
                )

            # ------------------------------------------------------------------
            # Stage 5: Manual Campaign Send & Audit Logging (DRAFT_GENERATED -> INITIAL_SENT)
            # ------------------------------------------------------------------
            print("\n[Stage 5] Manual Initial Send & Audit Trail (DRAFT_GENERATED -> INITIAL_SENT)")
            with patch("outreach.tasks._send_single_email", return_value=(True, "Sent")) as mock_smtp:
                run = CampaignRun.objects.create(
                    operation=CampaignRun.Operation.INITIAL,
                    total=2,
                )
                send_res = send_automated_pings(
                    run_id=run.pk,
                )
                assert send_res["status"] == "ok" and send_res["sent"] == 2
                assert mock_smtp.call_count == 2

            for target in (prof_client, cto_client):
                target.refresh_from_db()
                assert (
                    target.status == Client.Status.INITIAL_SENT
                ), f"Expected INITIAL_SENT, got {target.status}"
                outbound = OutboundEmail.objects.get(
                    idempotency_key=f"initial:{target.pk}"
                )
                log_entry = ActionLog.objects.filter(
                    client=target, outbound_email=outbound
                ).first()
                assert outbound.status == OutboundEmail.DeliveryStatus.SENT
                assert log_entry is not None
                print(
                    f"  [OK] Sent Initial Email -> {target.contact_person} <{target.email}> | "
                    f"State: {target.status} | OutboundID: {outbound.message_id}"
                )

            # ------------------------------------------------------------------
            # Stage 6: Manual Follow-Up Queue & Dispatch (FOLLOWUP_READY -> FOLLOWUP_SENT)
            # ------------------------------------------------------------------
            print("\n[Stage 6] Manual Follow-Up Queue & State Transition (INITIAL_SENT -> FOLLOWUP_READY -> FOLLOWUP_SENT)")
            # Simulate 4 days elapsed since initial contact (3-day round-1 interval)
            four_days_ago = timezone.now() - timedelta(days=4)
            Client.objects.filter(pk=prof_client.pk).update(
                last_contacted_at=four_days_ago,
                status=Client.Status.FOLLOWUP_READY,
            )
            prof_client.refresh_from_db()
            assert prof_client.is_followup_due is True

            # Inspect Follow-Up Queue GET view (must NOT auto-send anything)
            q_resp = web.get(reverse("outreach:followup_queue"))
            assert q_resp.status_code == 200
            assert q_resp.context["due_count"] >= 1
            print(
                f"  [OK] Follow-Up Queue View (/followup-queue/): "
                f"due_count={q_resp.context['due_count']} (Zero auto-send on page load)"
            )

            # Trigger manual single follow-up via UI endpoint
            with patch("outreach.tasks._send_single_email", return_value=(True, "Sent")) as mock_fup_smtp:
                fup_resp = web.post(
                    reverse("outreach:send_single_followup", args=[prof_client.pk]),
                    follow=True,
                )
                assert fup_resp.status_code == 200
                assert mock_fup_smtp.call_count == 1
                smtp_kwargs = mock_fup_smtp.call_args.kwargs
                assert smtp_kwargs["in_reply_to"], "Follow-up must include In-Reply-To header"

            prof_client.refresh_from_db()
            fup_outbound = OutboundEmail.objects.get(
                idempotency_key=f"followup:{prof_client.pk}:1"
            )
            assert prof_client.status == Client.Status.FOLLOWUP_SENT
            assert prof_client.followup_count == 1
            assert prof_client.next_followup_at is not None
            print(
                f"  [OK] Manual Follow-Up #1 Sent -> {prof_client.contact_person} | "
                f"State: {prof_client.status} | followup_count={prof_client.followup_count}"
            )
            print(f"       Follow-Up Subject : {fup_outbound.subject}")
            print(f"       In-Reply-To       : {smtp_kwargs['in_reply_to']}")

            # Raise rollback sentinel so dry-run leaves the local SQLite DB spotless
            raise _RollbackDryRun()

    except _RollbackDryRun:
        print("\n[Cleanup] Rolled back temporary dry-run database records cleanly.")

    print("\n" + "=" * 78)
    print("SUCCESS: ALL 6 END-TO-END DRY-RUN STAGES COMPLETED WITH ZERO ERRORS!")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(run_dry_run())
