"""
Audit prompts and templates for the word 'lab'.
"""

import os
from pathlib import Path
import re

BASE_DIR = Path(__file__).resolve().parent.parent
TARGETS = [
    BASE_DIR / "templates",
    BASE_DIR / "outreach" / "templates",
]

PATTERN = re.compile(r"\b(lab|labs)\b", re.IGNORECASE)


def audit_lexicon() -> bool:
    issues = []
    for target in TARGETS:
        if target.is_file():
            files = [target]
        elif target.is_dir():
            files = [p for p in target.rglob("*") if p.is_file() and p.suffix in {".html", ".txt", ".py"}]
        else:
            continue

        for f in files:
            with open(f, "r", encoding="utf-8") as fh:
                for line_no, line in enumerate(fh, 1):
                    if PATTERN.search(line):
                        issues.append((str(f.relative_to(BASE_DIR)), line_no, line.strip()))

    if issues:
        print(f"FAILED: Found {len(issues)} occurrence(s) of 'lab' in prompts or templates:")
        for rel_path, line_no, text in issues:
            print(f"  {rel_path}:{line_no}: {text}")
        return False

    print("SUCCESS: Zero occurrences of 'lab' found in prompts and templates!")
    return True


if __name__ == "__main__":
    audit_lexicon()
