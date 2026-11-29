#!/usr/bin/env python
"""
Standalone Vertex AI Application Default Credentials (ADC) Health-Check Script.

Verifies:
1. GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_LOCATION (default: us-central1) in .env
2. Local Google Application Default Credentials (`google.auth.default()`)
3. A live 10-token ping to Vertex AI (`gemini-2.5-flash` by default) with zero API keys

Usage:
    python scripts/test_vertex_adc.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", override=False)


def _print_adc_troubleshooting(project: str = "your-gcp-project-id") -> None:
    print("\n" + "=" * 72)
    print("TROUBLESHOOTING: Google Application Default Credentials (ADC)")
    print("=" * 72)
    print("This application authenticates strictly via Google Cloud ADC (no API keys).")
    print("Please run the following commands in your terminal:\n")
    print("  1. Log in to the Google Cloud CLI:")
    print("       gcloud auth login\n")
    print(f"  2. Set your active Google Cloud project:")
    print(f"       gcloud config set project {project}\n")
    print("  3. Enable the Vertex AI API on your project:")
    print(f"       gcloud services enable aiplatform.googleapis.com --project={project}\n")
    print("  4. Generate local Application Default Credentials (ADC):")
    print("       gcloud auth application-default login\n")
    print("  5. Set your quota project for ADC:")
    print(f"       gcloud auth application-default set-quota-project {project}")
    print("=" * 72 + "\n")


def run_vertex_adc_health_check() -> int:
    project = (os.getenv("GOOGLE_CLOUD_PROJECT") or "").strip()
    location = (os.getenv("GOOGLE_CLOUD_LOCATION") or "us-central1").strip() or "us-central1"
    model = (os.getenv("GEMINI_MODEL") or "gemini-2.5-flash").strip() or "gemini-2.5-flash"

    print("=== Vertex AI ADC Health Check ===")
    print(f"Project  : {project or '<NOT SET>'}")
    print(f"Location : {location}")
    print(f"Model    : {model}")

    if not project:
        print("\n[FAIL] GOOGLE_CLOUD_PROJECT is not set in your .env file.")
        _print_adc_troubleshooting()
        return 1

    # Step 1: Verify ADC credentials exist locally
    try:
        import google.auth
        from google.auth.exceptions import DefaultCredentialsError

        credentials, adc_project = google.auth.default()
        print(
            f"[OK] ADC credentials detected (type={type(credentials).__name__}, "
            f"default_project={adc_project or 'None'})."
        )
    except DefaultCredentialsError as exc:
        print(f"\n[FAIL] Google Application Default Credentials not found: {exc}")
        _print_adc_troubleshooting(project)
        return 1
    except Exception as exc:
        print(f"\n[FAIL] Unexpected error checking ADC credentials: {exc}")
        _print_adc_troubleshooting(project)
        return 1

    # Step 2: Send 10-token ping to Vertex AI via google-genai SDK
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(
            vertexai=True,
            project=project,
            location=location,
            http_options=types.HttpOptions(timeout=30000),
        )
        response = client.models.generate_content(
            model=model,
            contents="Reply with exactly: OK",
            config=types.GenerateContentConfig(
                temperature=0,
                max_output_tokens=10,
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        reply_text = (getattr(response, "text", "") or "").strip()
        usage = getattr(response, "usage_metadata", None)
        prompt_tokens = getattr(usage, "prompt_token_count", None)
        output_tokens = getattr(usage, "candidates_token_count", None)
        total_tokens = getattr(usage, "total_token_count", None)

        if "OK" not in reply_text.upper():
            print(f"\n[FAIL] Unexpected model reply: {reply_text!r}")
            return 1

        print(f"[OK] Vertex AI response: {reply_text!r}")
        print(
            f"[OK] Token usage: prompt={prompt_tokens}, output={output_tokens}, "
            f"total={total_tokens} (<=10 token health-check budget)"
        )
        print("\nSUCCESS: Vertex AI Gemini via ADC is configured and ready!")
        return 0
    except Exception as exc:
        print(f"\n[FAIL] Vertex AI request failed: {exc}")
        _print_adc_troubleshooting(project)
        return 1


if __name__ == "__main__":
    sys.exit(run_vertex_adc_health_check())
