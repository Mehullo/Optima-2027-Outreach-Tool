# AGENTS.md

## Project
Optima Outreach — Local AI Corporate Sponsorship & Association Cold-Mailing Platform (Optima, Department of Industrial & Systems Engineering, IIT Kharagpur).

## Core Objective
Local-first web application for drafting, dispatching, and tracking personalized corporate sponsorship and partnership outreach emails for **Optima, IIT Kharagpur** across diverse industries (Automobile, FMCG, Food & Beverage, EdTech, Entertainment & Media, Tech & Software, Supply Chain & Logistics, Finance & FinTech, Consulting, Consumer & Lifestyle, Manufacturing, etc.). Powered strictly by **Google Cloud Vertex AI (Gemini via ADC)** with a unified adaptive prompting architecture, low-token past-sponsorship context injection, automated brochure attachment, and manual follow-up control.

## Non-Negotiable Scope
- **Vertex AI via ADC ONLY:** All LLM calls MUST route through Google Cloud Vertex AI using Application Default Credentials (ADC) so GCP credits are utilized. Do NOT use standard Gemini Studio API keys, OpenAI, or Anthropic APIs.
- **Configurable Multi-Tier LLM Routing (`.env`):** Never hardcode `"gemini-*"` model strings in `outreach/`. Route every LLM call through `.env` / `settings.py` tiers:
  - `GEMINI_FRONTIER_MODEL`: Stage 0 initial outreach (with live Google Search grounding) and AI Warm Sponsor priority ranking.
  - `GEMINI_MEDIUM_MODEL`: Sponsor Synergy & Pitch Brief generation for warm leads.
  - `GEMINI_LITE_MODEL`: Follow-ups (Stages 1–3, no web search), batch AI relevancy screening, and batched reply sentiment classification.
- **Unified Adaptive Prompting (No Dual-Track Split):** Do NOT maintain separate Academic/Professor vs. Industry tracks or separate prompts per industry. Use ONE unified prompt architecture (Stages 0, 1, 2, 3) that automatically adapts the pitch (stalls/sampling/youth branding vs. hackathons/case competitions/workshops/seminars) based on the company's `industry_category` and live web grounding.
- **Past Sponsorship Context Engine (Zero Token Waste):** Do NOT dump long static brochures into every prompt. Use structured JSON/SQLite **Optima Fest Profile** + tag-matched **Past Sponsor Proof Points** (e.g., Optym, Air India, Blue Yonder, TCS, FlexSim, Delhivery, GeeksforGeeks, etc.) so only the fest overview and top 2–3 industry-relevant past sponsors are injected per email.
- **Automated Brochure Delivery:** Stage 0 initial outreach automatically attaches the cached Google Drive Sponsorship Brochure PDF (`Optima_IITKGP_Association_Proposal.pdf`) with zero body hyperlinks. Stages 1–3 follow-ups skip the PDF attachment and include only the inline Google Drive link.
- **Local-First Execution & Manual Follow-Up Control:** The app runs intermittently on a personal laptop, NOT 24/7 on a cloud server. Do NOT run unattended background daemons or cron jobs that send emails without user action. Follow-ups use calendar-day intervals (`3 / 5 / 9` days), run pre-flight inbox sync, and are strictly blocked for `Replied` or `Bounced` contacts.
- **Strict Pipeline Data Preservation:** Never delete, flush, reset, or overwrite existing contacts, email logs, message IDs, reply outcomes, or `PromptTemplate` / `Profile` rows in `db.sqlite3`. All schema changes must be additive and non-destructive.
- **Editable Prompt Layer:** Never leave prompts exclusively hardcoded in backend files. Persist and expose all prompts in **Prompt Studio** (`PromptTemplate` in SQLite) and document their exact file/line origins in `README.md`.
- **Optima Brand Identity & UI:** Maintain the clean, faint warm-orange theme inspired by `https://optima.org.in/` with crisp white surfaces, high contrast, and zero leftover internship/professor/CV/CGPA terminology.
- **Dependency Hygiene:** Audit and lock `requirements.txt` (`python -m pip check`) after **every single phase** whenever packages are added, removed, or upgraded.

## No-Hallucination
- Inspect the repository before changing it (`AGENTS.md`, `docs/DEVELOPMENT_LOG.md`, `requirements.txt`, and target source files).
- Prefer official Google Cloud Vertex AI (`google-genai`) documentation for ADC, grounding, and structured output claims.
- If uncertain about an API, IMAP/SMTP behavior, or DNS/MX check, say `NOT VERIFIED`.
- Never fabricate file paths, line numbers, APIs, package versions, test results, sponsor metrics, or UI states.
- Never claim a prompt, model tier, or feature is wired to the UI unless the binding actually exists in code.
- Never claim a test, migration, or dry-run passed unless the command was actually executed in the terminal.

## Change Discipline
1. **Inspect** (`AGENTS.md`, `docs/PHASE_STATUS.md`, `docs/DEVELOPMENT_LOG.md`, and target source files).
2. **Plan** (state the small, coherent change chunk and confirm zero data loss).
3. **Implement** the scoped changes without altering unrelated prompts or pipeline data.
4. **Verify** (run `python manage.py check`, targeted unit tests, read-only DB record count checks, and `python -m pip check`).
5. **Update** `requirements.txt` (if changed) and project documentation.
6. **Report** changed files, DB integrity counts, and terminal evidence.

## Documentation & Dependency Updates
After **every** phase or feature update, keep these synchronized:
- `requirements.txt` (audited via `python -m pip check`)
- `README.md` (beginner setup, ADC guide, `.env` model tier config, exact prompt file locations, and Optima brochure/sponsor setup)
- `docs/PHASE_STATUS.md`
- `docs/DEVELOPMENT_LOG.md`
- `docs/ARCHITECTURE.md` (if architecture changes)
- `docs/DECISIONS.md` (if design decisions change)
- `docs/TESTING.md` (if test coverage changes)
- `CHANGELOG.md` (at phase milestones)

## Time & Version Tracking
Every log entry in `docs/DEVELOPMENT_LOG.md` must include:
Date, Phase, Goal, Changes, Files changed, `requirements.txt` status, Commands/tools, Verification (including DB preservation counts), Result, Known issues, and Next step.
Always pull the actual environment date/time from the terminal; never invent timestamps.

## Stop Conditions
Stop and ask before proceeding if:
- Requirements conflict or scope would materially expand.
- Any destructive database migration, reset, or bulk deletion is proposed.
- A license, third-party dependency, or Vertex AI ADC / Gmail SMTP-IMAP behavior cannot be verified.
- An edit would alter user-saved `PromptTemplate` copy outside the explicitly requested scope.