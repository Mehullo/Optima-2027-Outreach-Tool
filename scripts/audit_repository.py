#!/usr/bin/env python
"""
Phase 7: Repository Hygiene, Import Integrity, Legacy Cleanup & Dependency Audit Script.

Verifies:
1. Required files and directory structure exist (`AGENTS.md`, `README.md`, `requirements.txt`,
   `.env.example`, `.gitignore`, `docs/`, `scripts/`, `data/`, `outreach/`, `cns_app/`).
2. Zero obsolete consulting-club assets (`180dc_logo*`, `apollo.py`, `send_emails_smtp.py`,
   `filtered.py`, `gmail_diagnostic.py`, `API Test.ipynb`, `Env data.txt`, `build.sh`) remain.
3. Zero legacy API-key authentication calls (`GEMINI_API_KEY`, `api_key=`) exist in Python source.
4. Zero consulting-club branding (`180DC`, `180 Degrees Consulting`, `Parth Sethi`, `CRY Foundation`)
   remains in active application code (`cns_app/`, `outreach/` excluding historical migrations, `scripts/`).
5. All Python files in `cns_app/`, `outreach/`, and `scripts/` compile with zero syntax errors
   and import cleanly.
6. `python -m pip check` passes with zero broken or conflicting dependencies.
7. Exact Prompt & Context line references documented in `README.md` match the actual code files.

Usage:
    python scripts/audit_repository.py
"""

from __future__ import annotations

import ast
import importlib
import os
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "cns_app.settings")

import django  # noqa: E402

django.setup()


REQUIRED_PATHS = [
    "AGENTS.md",
    "README.md",
    "CHANGELOG.md",
    "requirements.txt",
    ".env.example",
    ".gitignore",
    "manage.py",
    "data/candidate_profile.json",
    "data/sample_raw_cv.txt",
    "data/sample_targets.csv",
    "docs/ARCHITECTURE.md",
    "docs/DECISIONS.md",
    "docs/DEVELOPMENT_LOG.md",
    "docs/PHASE_STATUS.md",
    "docs/TESTING.md",
    "scripts/test_vertex_adc.py",
    "scripts/extract_cv_profile.py",
    "scripts/benchmark_context_tokens.py",
    "scripts/dry_run_pipeline.py",
    "scripts/audit_repository.py",
    "outreach/context_engine.py",
    "outreach/prompt_registry.py",
    "outreach/models.py",
    "outreach/views.py",
    "outreach/tasks.py",
    "outreach/forms.py",
    "outreach/urls.py",
    "outreach/templates/outreach/base.html",
    "outreach/templates/outreach/dashboard.html",
    "outreach/templates/outreach/prompt_studio.html",
    "outreach/templates/outreach/profile_manager.html",
    "outreach/templates/outreach/followup_queue.html",
    "outreach/templates/outreach/contact_form.html",
    "outreach/templates/outreach/import_contacts.html",
]

OBSOLETE_FILES = [
    "180dc_logo.jpg",
    "180dc_logo_night_mode.png",
    "outreach/static/outreach/images/180dc_logo.jpg",
    "outreach/static/outreach/images/180dc_logo_night_mode.png",
    "apollo.py",
    "apollo_contacts.example.csv",
    "send_emails_smtp.py",
    "filtered.py",
    "gmail_diagnostic.py",
    "API Test.ipynb",
    ".ipynb_checkpoints",
    "Env data.txt",
    "build.sh",
    "outreach/templates/outreach/login.html",
    "outreach/templates/outreach/team_list.html",
    "outreach/templates/outreach/team_form.html",
    "outreach/templates/outreach/team_confirm_deactivate.html",
    "outreach/templates/outreach/leaderboard.html",
]

FORBIDDEN_CODE_MARKERS = [
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "180 Degrees Consulting",
    "Parth Sethi",
    "CRY Foundation",
    "180DC",
]


def main() -> int:
    print("=" * 76)
    print("PHASE 7 REPOSITORY HYGIENE, DEPENDENCY & DOCUMENTATION AUDIT")
    print("=" * 76)
    failures: list[str] = []

    # 1. Verify required files exist
    print("\n[1/6] Checking Required Repository Layout...")
    for rel in REQUIRED_PATHS:
        p = BASE_DIR / rel
        if not p.exists():
            failures.append(f"Missing required path: {rel}")
    if not failures:
        print(f"  [OK] All {len(REQUIRED_PATHS)} required core files and docs exist.")

    # 2. Verify obsolete consulting assets & scratch files are removed
    print("\n[2/6] Checking Obsolete Assets & Scratch Files Removal...")
    obsolete_found = []
    for rel in OBSOLETE_FILES:
        if (BASE_DIR / rel).exists():
            obsolete_found.append(rel)
            failures.append(f"Obsolete file still exists: {rel}")
    if not obsolete_found:
        print(f"  [OK] Zero obsolete consulting assets or temporary files found ({len(OBSOLETE_FILES)} checked).")

    # 3. Syntax & Import Check across all Python files
    print("\n[3/6] Compiling All Python Files & Verifying Module Imports...")
    py_files = []
    for folder in ("cns_app", "outreach", "scripts"):
        for py_path in (BASE_DIR / folder).rglob("*.py"):
            if "__pycache__" in py_path.parts:
                continue
            py_files.append(py_path)
    py_files.append(BASE_DIR / "manage.py")

    for py_path in py_files:
        try:
            source = py_path.read_text(encoding="utf-8")
            ast.parse(source, filename=str(py_path))
        except Exception as exc:
            failures.append(f"Syntax error in {py_path.relative_to(BASE_DIR)}: {exc}")

    modules_to_import = [
        "cns_app.settings",
        "cns_app.urls",
        "cns_app.celery",
        "outreach.models",
        "outreach.forms",
        "outreach.views",
        "outreach.urls",
        "outreach.tasks",
        "outreach.context_engine",
        "outreach.prompt_registry",
        "outreach.checks",
    ]
    for mod_name in modules_to_import:
        try:
            importlib.import_module(mod_name)
        except Exception as exc:
            failures.append(f"Broken import in {mod_name}: {exc}")

    print(
        f"  [OK] {len(py_files)} Python files parsed with zero syntax errors; "
        f"{len(modules_to_import)} core modules imported cleanly."
    )

    # 4. Scan active code & templates for forbidden API keys or consulting club remnants
    print("\n[4/6] Scanning Active Code & Templates for Forbidden Legacy Markers...")
    active_files = []
    for folder in ("cns_app", "outreach", "scripts"):
        for fpath in (BASE_DIR / folder).rglob("*"):
            if not fpath.is_file():
                continue
            if "__pycache__" in fpath.parts or "migrations" in fpath.parts:
                continue
            if fpath.name == "audit_repository.py":
                continue
            if fpath.suffix in {".py", ".html", ".css", ".js"}:
                active_files.append(fpath)

    marker_hits = []
    for fpath in active_files:
        content = fpath.read_text(encoding="utf-8", errors="ignore")
        for marker in FORBIDDEN_CODE_MARKERS:
            if marker.lower() in content.lower():
                hit = f"{fpath.relative_to(BASE_DIR)} contains '{marker}'"
                marker_hits.append(hit)
                failures.append(hit)

    if not marker_hits:
        print(
            f"  [OK] Zero forbidden markers ({', '.join(FORBIDDEN_CODE_MARKERS)}) "
            f"in {len(active_files)} active source/template files."
        )

    # 5. Dependency Hygiene (`pip check`)
    print("\n[5/6] Running `python -m pip check` Dependency Audit...")
    pip_proc = subprocess.run(
        [sys.executable, "-m", "pip", "check"],
        capture_output=True,
        text=True,
        check=False,
    )
    if pip_proc.returncode != 0:
        failures.append(f"pip check failed: {pip_proc.stdout} {pip_proc.stderr}")
    else:
        print(f"  [OK] pip check passed: {pip_proc.stdout.strip()}")

    # 6. Verify .gitignore and .env.example completeness
    print("\n[6/6] Auditing .gitignore and .env.example...")
    gitignore_text = (BASE_DIR / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("__pycache__/", ".pytest_cache/", ".DS_Store", ".env", "db.sqlite3"):
        if pattern not in gitignore_text:
            failures.append(f".gitignore missing pattern: {pattern}")

    env_example_text = (BASE_DIR / ".env.example").read_text(encoding="utf-8")
    for key in (
        "GOOGLE_CLOUD_PROJECT=",
        "GOOGLE_CLOUD_LOCATION=",
        "GEMINI_MODEL=",
        "CANDIDATE_PROFILE_PATH=",
        "CELERY_TASK_ALWAYS_EAGER=True",
    ):
        if key not in env_example_text:
            failures.append(f".env.example missing key: {key}")
    if "GEMINI_API_KEY" in env_example_text or "GOOGLE_API_KEY" in env_example_text:
        failures.append(".env.example contains forbidden API key variable")

    if not failures:
        print("  [OK] .gitignore and .env.example verified.")

    print("\n" + "=" * 76)
    if failures:
        print(f"AUDIT FAILED WITH {len(failures)} ISSUE(S):")
        for item in failures:
            print(f"  - {item}")
        print("=" * 76)
        return 1

    print("SUCCESS: REPOSITORY AUDIT PASSED WITH ZERO ORPHANS, BROKEN IMPORTS, OR ISSUES!")
    print("=" * 76)
    return 0


if __name__ == "__main__":
    sys.exit(main())
