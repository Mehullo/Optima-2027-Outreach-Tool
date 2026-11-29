# Optima Outreach — AI Corporate Sponsorship & Association Platform

**Optima Outreach** is a local-first web application built for **Optima** (the annual Techno-Optimization Fest of the Department of Industrial & Systems Engineering, **IIT Kharagpur**, est. 1973). It drafts, dispatches, and tracks personalized corporate sponsorship and partnership outreach emails across diverse industries — powered strictly by **Google Cloud Vertex AI (Gemini via ADC)**.

---

## Core Capabilities

- **Unified Adaptive Prompt Architecture (Stages 0–3):** One editable prompt track (`optima_sponsorship`) that automatically adapts the pitch per company using its `industry_category` and live **Google Search grounding**:
  - **Consumer / FMCG / Food & Beverage / Automobile / Lifestyle / Entertainment:** Pitches high-energy youth visibility across 15,000+ IIT Kharagpur students (80% aged 18–25), interactive campus stalls, product sampling/demos, flagship branding, and digital campaigns.
  - **Tech / Software / AI / Analytics / Supply Chain / Consulting / FinTech / EdTech / Manufacturing:** Pitches co-hosting live Hackathons, Case Study / Model-Building Competitions (citing our Blue Yonder NLP.py benchmark: 186 teams, 24,000+ Unstop views), or hands-on Workshops/Seminars across 23 IITs, 21 IIMs, and 31 NITs.
- **Token-Efficient Past Sponsorship Context Engine (2-Tier):** Instead of dumping multi-page brochures into every prompt, injects only the ~60-word **Optima Fest Overview** plus the **top 2–3 industry-matched past sponsors** (Optym, Air India, Blue Yonder, TCS, FlexSim, Delhivery & Sabre, GeeksforGeeks, Owl Prints / Woman's Era / CampusVarta).
- **Automated Sponsorship Brochure Delivery:**
  - **Stage 0 (Initial Pitch):** Automatically attaches the cached Google Drive brochure PDF as `Optima_IITKGP_Association_Proposal.pdf` with zero body hyperlinks.
  - **Stages 1–3 (Follow-ups):** Skips the PDF attachment and includes only the inline Google Drive link.
- **Batch CSV / Excel Import with Industry Tagging:** Upload spreadsheets with flexible headers (`Company / Brand`, `Contact Name`, `Designation / Role`, `Email`, `Industry / Sector`, `Notes / Pitch Context`, `LinkedIn / Website`) and either auto-detect each row's industry or apply a single batch industry tag to the entire upload.
- **Local-First Manual Follow-Up Control:** Designed for intermittent laptop execution (no unattended background send daemons). Calendar-day follow-up intervals (`3 / 5 / 9` days), pre-flight IMAP inbox sync, and strict exclusion for `Replied` or `Bounced` contacts.

---

## Quick Start (Beginner Setup)

### 1. Prerequisites
- **OS & Python Runtime (Required for PyArmor Build):** Windows (`x86_64` / `amd64`) with **Python 3.14** (specifically built with Python 3.14.7)
- Google Cloud CLI (`gcloud`) with a billing-enabled GCP project for Vertex AI
- A Gmail / Google Workspace account with a 16-character **App Password** (for SMTP send & IMAP reply/bounce sync)

### 2. Clone & Install Dependencies
```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m pip check
```

### 3. Authenticate Google Cloud Vertex AI via ADC
Optima Outreach routes **100% of LLM calls through Google Cloud Vertex AI using Application Default Credentials (ADC)** so GCP credits are utilized. Do **not** use Gemini Studio API keys.

```powershell
gcloud auth application-default login
gcloud auth application-default set-quota-project YOUR_GCP_PROJECT_ID
```

### 4. Configure `.env`
Copy `.env.example` to `.env` and fill in your GCP project, model tiers, and mailbox credentials:

```ini
DEBUG=True
DJANGO_ENV=development
SECRET_KEY=replace-with-a-random-local-secret

# Google Cloud Vertex AI (ADC only — no API keys)
GOOGLE_CLOUD_PROJECT=your-gcp-project-id
GOOGLE_CLOUD_LOCATION=global

# Configurable Multi-Tier Gemini Routing
GEMINI_FRONTIER_MODEL=gemini-4-hydrogen
GEMINI_MEDIUM_MODEL=gemini-3.8-flash
GEMINI_LITE_MODEL=gemini-3.5-flash-lite

# Gmail SMTP / IMAP (or configure via My Mailbox in UI)
EMAIL_HOST=smtp.gmail.com
EMAIL_PORT=587
EMAIL_USE_TLS=True
EMAIL_HOST_USER=your-email@optima.org.in
EMAIL_HOST_PASSWORD=your-16-char-app-password
IMAP_HOST=imap.gmail.com
IMAP_PORT=993

# Optima Sponsorship Brochure (Google Drive public link)
BROCHURE_DRIVE_URL=https://drive.google.com/file/d/YOUR_FILE_ID/view?usp=sharing
```

| Tier Variable | Purpose |
| :--- | :--- |
| `GEMINI_FRONTIER_MODEL` | Stage 0 initial sponsorship pitches (with live Google Search grounding) & Warm Sponsor priority ranking |
| `GEMINI_MEDIUM_MODEL` | Sponsor Synergy & Pitch Brief generation for warm leads |
| `GEMINI_LITE_MODEL` | Follow-ups (Stages 1–3, no web search), batch AI relevancy screening, and batched reply sentiment classification |

### 5. Run Migrations & Start the Local Server
```powershell
python manage.py migrate
python manage.py runserver
```
Open `http://127.0.0.1:8000/` in your browser.

---

## Optima Brochure, Logo & Past Sponsors Setup

1. **Profile Manager (`/profile-manager/`):**
   - Set your **Sender Name**, **Sender Designation** (e.g., `Core Team | Sponsorship & Marketing`), **Fest Edition** (`Optima 2027`), Email, Phone, and LinkedIn URL.
   - Paste your public Google Drive Sponsorship Brochure link (`Anyone with the link → Viewer`) and click **Sync Brochure PDF**. The app downloads and caches it to `media/cache/brochure_cached.pdf` and attaches it on Stage 0 emails as `Optima_IITKGP_Association_Proposal.pdf`.
   - Review or edit the **Optima Fest Core Overview** (~60 words) and the **Past Sponsors & Association Proof Points** cards (with comma-separated industry tags).
2. **Email Signature Logo:**
   - Place the Optima logo at `assets/optima_logo.png` (embedded inline as `cid:optima_logo` in the two-column HTML signature; falls back cleanly to `assets/signature_logo.png` if absent).

---

## Prompt Architecture & Exact File Origins

All outreach prompts are persisted in SQLite (`PromptTemplate`, track `optima_sponsorship`) and fully editable in **Prompt Studio (`/prompt-studio/`)**. Default seed definitions live in [`outreach/prompt_registry.py`](outreach/prompt_registry.py):

| Stage | Slug | Default Constant | Source Lines (`outreach/prompt_registry.py`) |
| :--- | :--- | :--- | :--- |
| Stage 0: Initial Sponsorship Pitch | `initial_pitch` | `DEFAULT_OPTIMA_SYSTEM_PROMPT` / `DEFAULT_OPTIMA_USER_TEMPLATE` | Lines 14–73 |
| Stage 1: Follow-up 1 (3 Days) | `followup_1` | `DEFAULT_OPTIMA_FOLLOWUP_1_SYSTEM` / `DEFAULT_OPTIMA_FOLLOWUP_1_USER` | Lines 82–113 |
| Stage 2: Follow-up 2 (5 Days) | `followup_2` | `DEFAULT_OPTIMA_FOLLOWUP_2_SYSTEM` / `DEFAULT_OPTIMA_FOLLOWUP_2_USER` | Lines 115–146 |
| Stage 3: Follow-up 3 (9 Days) | `followup_3` | `DEFAULT_OPTIMA_FOLLOWUP_3_SYSTEM` / `DEFAULT_OPTIMA_FOLLOWUP_3_USER` | Lines 148–178 |

**Supporting Modules:**
- [`outreach/context_engine.py`](outreach/context_engine.py) — 2-Tier Optima Fest Overview & local Past Sponsor tag matcher (`build_tier1_candidate_context`)
- [`outreach/generator.py`](outreach/generator.py) — Stage 0 Vertex AI generation with Google Search grounding, corporate subject sanitizer (`sanitize_subject_line`), and copy polisher
- [`outreach/utils/brochure_loader.py`](outreach/utils/brochure_loader.py) — Google Drive Sponsorship Brochure auto-downloader & local PDF cache
- [`outreach/tasks.py`](outreach/tasks.py) — Campaign dispatch, multi-stage follow-up generation, MIME brochure attachment, inline `cid:optima_logo` signature, and IMAP reply/bounce sync
- [`outreach/templates/outreach/signature.html`](outreach/templates/outreach/signature.html) & [`signature.txt`](outreach/templates/outreach/signature.txt) — Optima two-column email signature

---

## Verification & Health Checks

```powershell
python manage.py check
python -m pip check
```
