#!/usr/bin/env python
"""
One-Time Candidate CV Parser & Profile Extractor (Phase 3 Tier 1).

Reads a raw CV text/markdown file (or default `data/sample_raw_cv.txt`), calls
Vertex AI Gemini via Application Default Credentials (ADC) once, and writes a
compact, token-efficient `data/candidate_profile.json` file containing:
  - `core_bio`: ~50-word high-density summary (Education, GPA, Core Skills) (~70 tokens)
  - `snippets`: Modular 2-sentence project/experience cards tagged by domain

Usage:
    python scripts/extract_cv_profile.py [path/to/raw_cv.txt]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
load_dotenv(BASE_DIR / ".env", override=False)

from outreach.context_engine import (  # noqa: E402
    DEFAULT_PROFILE_PATH,
    estimate_tokens,
    extract_candidate_profile_from_cv,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract a structured candidate_profile.json from a raw CV using Vertex AI ADC."
    )
    parser.add_argument(
        "cv_path",
        nargs="?",
        default=str(BASE_DIR / "data" / "sample_raw_cv.txt"),
        help="Path to raw CV text file (default: data/sample_raw_cv.txt)",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_PROFILE_PATH),
        help="Output JSON path (default: data/candidate_profile.json)",
    )
    args = parser.parse_args()

    cv_file = Path(args.cv_path)
    if not cv_file.exists():
        print(f"[ERROR] Raw CV file not found: {cv_file}")
        return 1

    raw_cv_text = cv_file.read_text(encoding="utf-8")
    raw_tokens = estimate_tokens(raw_cv_text)
    print(f"Loaded raw CV from {cv_file} ({len(raw_cv_text)} chars, ~{raw_tokens} tokens).")
    print("Calling Vertex AI Gemini via ADC for one-time structured extraction...")

    profile = extract_candidate_profile_from_cv(
        raw_cv_text,
        output_path=args.output,
    )
    core_bio = profile.get("core_bio", "")
    snippets = profile.get("snippets", [])
    bio_words = len(core_bio.split())
    bio_tokens = estimate_tokens(core_bio)

    print(f"[OK] Saved structured profile to: {args.output}")
    print(f"[OK] Candidate: {profile.get('candidate_name')} ({profile.get('candidate_role')})")
    print(f"[OK] core_bio ({bio_words} words, ~{bio_tokens} tokens): {core_bio}")
    print(f"[OK] Extracted {len(snippets)} modular domain-tagged snippets:")
    for snip in snippets:
        print(f"     - [{', '.join(snip.get('tags', []))}] {snip.get('title')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
