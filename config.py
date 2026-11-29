"""
Internship Outreach AI - Configuration & Global URL References.
"""

import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# Google Drive link to candidate CV
CV_DRIVE_URL = os.getenv(
    "CV_DRIVE_URL",
    "https://drive.google.com/file/d/your-cv-id/view?usp=sharing",
)

# Cached CV binary path downloaded from Google Drive
CV_CACHE_PATH = BASE_DIR / "media" / "cache" / "cv_cached.pdf"

# Professional LinkedIn Profile URL
LINKEDIN_URL = os.getenv(
    "LINKEDIN_URL",
    "",
)

# Path to the institutional logo for CID inline email signatures
SIGNATURE_LOGO_PATH = BASE_DIR / "assets" / "signature_logo.png"
