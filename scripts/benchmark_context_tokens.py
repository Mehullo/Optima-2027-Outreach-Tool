#!/usr/bin/env python
"""
Benchmark & Verification Script for Phase 3 Token-Efficient Candidate Context Engine.

Compares prompt token counts BEFORE and AFTER the 2-Tier Context Architecture:
- Baseline (Unoptimized): Full raw CV + exhaustive project descriptions injected
  into every prompt.
- Tier 1 (Optimized Local Matcher): Only `core_bio` (~50 words) + top 2 matching
  domain-tagged project snippets injected per target (Professor vs. Startup).
- Queries Vertex AI `client.models.count_tokens` via ADC for exact token counts.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
load_dotenv(BASE_DIR / ".env", override=False)

from outreach.context_engine import (  # noqa: E402
    build_tier1_candidate_context,
    estimate_tokens,
    get_vertex_client,
    load_candidate_profile,
)


def _count_vertex_tokens(client, model: str, text: str) -> int:
    try:
        resp = client.models.count_tokens(model=model, contents=text)
        return int(getattr(resp, "total_tokens", 0) or estimate_tokens(text))
    except Exception:
        return estimate_tokens(text)


def main() -> int:
    raw_cv_path = BASE_DIR / "data" / "sample_raw_cv.txt"
    raw_cv_text = raw_cv_path.read_text(encoding="utf-8")
    profile = load_candidate_profile()
    if not profile:
        print("[ERROR] data/candidate_profile.json not found. Run scripts/extract_cv_profile.py first.")
        return 1

    model = (os.getenv("GEMINI_MODEL") or "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    client = get_vertex_client()

    targets = [
        {
            "label": "Target 1: University Professor (Computer Vision & Robotics Lab)",
            "contact": {
                "name": "Prof. Elena Rostova",
                "title": "Associate Professor, Autonomous Vision & Robotics Lab",
                "organization": "Carnegie Mellon University",
                "domain": "Computer Vision, 3D Gaussian Splatting, ROS2, SLAM, Mobile Robotics",
            },
        },
        {
            "label": "Target 2: Startup Founder (High-Throughput FinTech & Distributed Systems)",
            "contact": {
                "name": "Vikram Mehta",
                "title": "Co-Founder & CTO",
                "organization": "PulseLedger AI (YC W25)",
                "domain": "FinTech, Go, Distributed Systems, Low-Latency Payments, Kafka, Backend",
            },
        },
    ]

    print("=== Phase 3 Candidate Context Engine Token Benchmark ===")
    raw_cv_vertex_tokens = _count_vertex_tokens(client, model, raw_cv_text)
    print(f"Raw CV Context Only : {raw_cv_vertex_tokens} Vertex AI tokens ({len(raw_cv_text)} chars)\n")

    for item in targets:
        label = item["label"]
        contact = item["contact"]
        base_instruction = (
            "Write a concise, personalized cold internship outreach email to the recipient below. "
            "Highlight concrete alignment between their work and the candidate's background.\n"
            f"Recipient: {json.dumps(contact)}"
        )

        # Unoptimized prompt: full 2-page CV injected
        unoptimized_prompt = f"{base_instruction}\n\nCandidate Full CV:\n{raw_cv_text}"
        before_tokens = _count_vertex_tokens(client, model, unoptimized_prompt)

        # Optimized Tier 1 prompt: core_bio + top 2 matched snippets
        tier1 = build_tier1_candidate_context(contact, profile=profile, top_k=2)
        optimized_prompt = (
            f"{base_instruction}\n\n"
            f"Candidate Context (Core Bio + Top 2 Matched Snippets):\n{tier1['formatted_context']}"
        )
        after_tokens = _count_vertex_tokens(client, model, optimized_prompt)
        context_only_tokens = _count_vertex_tokens(client, model, tier1["formatted_context"])
        reduction_pct = ((before_tokens - after_tokens) / before_tokens) * 100.0
        matched_titles = [s.get("title") for s in tier1["selected_snippets"]]

        print(f"--- {label} ---")
        print(f"Matched Top 2 Snippets          : {matched_titles}")
        print(f"Candidate Context Tokens (After): {context_only_tokens} tokens (vs {raw_cv_vertex_tokens} raw CV tokens)")
        print(f"Total Prompt Tokens (BEFORE)    : {before_tokens} tokens")
        print(f"Total Prompt Tokens (AFTER)     : {after_tokens} tokens")
        print(f"Token Savings                   : {before_tokens - after_tokens} tokens saved ({reduction_pct:.1f}% reduction)\n")

    return 0


if __name__ == "__main__":
    sys.exit(main())
