"""
Celery tasks for local-first internship outreach email automation.

Pulls recipients from the Django Client database, generates personalized cold
outreach drafts and follow-ups via Google Cloud Vertex AI (strictly via ADC),
and logs every action in ActionLog and OutboundEmail.
"""

import email as email_lib
import html
import imaplib
import json
import logging
from pathlib import Path
import re
import smtplib
import socket
import time
from dataclasses import dataclass
from datetime import timedelta
from email.header import decode_header
from email.mime.application import MIMEApplication
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, make_msgid, parseaddr, parsedate_to_datetime

try:
    import markdown
except ImportError:
    markdown = None

from google import genai
from google.genai import types
from celery import shared_task
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from .prompt_registry import (
    DEFAULT_ACADEMIC_BODY_TPL,
    DEFAULT_ACADEMIC_SUBJECT,
    DEFAULT_ACADEMIC_SYSTEM_PROMPT,
    DEFAULT_STARTUP_BODY_TPL,
    DEFAULT_STARTUP_SUBJECT,
    DEFAULT_STARTUP_SYSTEM_PROMPT,
    get_active_system_prompt,
    get_active_user_template,
    get_default_subject,
    get_default_system_prompt,
)
from .context_engine import (
    batch_cache_manager,
    build_tier1_candidate_context,
    load_candidate_profile,
    resolve_cv_attachment_path,
    resolve_cv_delivery_mode,
)
from .models import (
    ActionLog,
    CampaignRun,
    Client,
    EmailReply,
    OutboundEmail,
    OutreachCampaign,
    TeamMember,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


class CampaignTemplateError(ValueError):
    """Raised when a campaign template cannot be rendered safely."""


class EmailGenerationError(RuntimeError):
    """Raised when AI generation fails and static fallback is disabled."""


@dataclass(frozen=True)
class EmailGenerationResult:
    """A generated email plus auditable provenance information."""

    subject: str
    body: str
    mode: str
    error: str = ""

    @property
    def can_send(self) -> bool:
        return bool(self.subject.strip() and self.body.strip())

    def metadata(self) -> dict[str, str]:
        payload = {"generation_mode": self.mode}
        if self.error:
            payload["generation_error"] = self.error
        return payload


_CAMPAIGN_PLACEHOLDER_RE = re.compile(
    r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}"
    r"|(?<!\{)\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}(?!\})"
)
_SECRET_REDACTIONS = (
    re.compile(r"(?i)(?:api[_ -]?key|key|token|authorization)\s*[=:]\s*[^\s,;]+"),
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"(?i)bearer\s+[0-9A-Za-z._~-]+"),
)


def _get_vertex_project() -> str:
    """Return the configured Google Cloud project ID for Vertex AI (ADC)."""
    return (getattr(settings, "GOOGLE_CLOUD_PROJECT", "") or "").strip()


def _get_vertex_location() -> str:
    """Return the configured Google Cloud region for Vertex AI (default us-central1)."""
    return (
        getattr(settings, "GOOGLE_CLOUD_LOCATION", "us-central1") or "us-central1"
    ).strip()


def _is_vertex_configured() -> bool:
    """Return True when Vertex AI project is configured for ADC authentication."""
    return bool(_get_vertex_project())


def _bool_setting(name: str, default: bool = False) -> bool:
    value = getattr(settings, name, default)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _bounded_int_setting(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(getattr(settings, name, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, maximum))


def _sanitize_generation_error(error) -> str:
    """Return a short diagnostic while removing credentials and line breaks."""
    if isinstance(error, BaseException):
        message = f"{error.__class__.__name__}: {error}"
    else:
        message = str(error)
    message = " ".join(message.split())
    for pattern in _SECRET_REDACTIONS:
        message = pattern.sub("[redacted]", message)
    return message[:300] or "Unknown generation error"


HONORIFIC_PREFIX_RE = re.compile(
    r"^(?:(?:prof(?:essor)?\.?|dr\.?|mr\.?|ms\.?|mrs\.?)\s+)+",
    re.IGNORECASE,
)


def parse_contact_name_and_salutation(
    raw_name: str,
    target_type: str = "Industry",
    company: str = "",
) -> dict[str, str]:
    """
    Parse corporate contact name to extract clean first/last names and build
    polished B2B salutations. Guarantees no orphaned greetings like 'Dear ,'.
    """
    raw_name = (raw_name or "").strip()
    cleaned = HONORIFIC_PREFIX_RE.sub("", raw_name).strip()

    parts = cleaned.split()
    first_name = parts[0] if parts else ""
    last_name = parts[-1] if len(parts) > 1 else first_name

    recipient_title = "Brand & Partnerships Lead"

    if not cleaned:
        org_name = company.strip() or "Partner"
        salutation_greeting = f"Dear {org_name} Team,"
        salutation_name = f"{org_name} Team"
        recipient_name = f"{org_name} Team"
        recipient_first_name = "Team"
    else:
        salutation_name = first_name
        salutation_greeting = f"Dear {first_name},"
        recipient_name = cleaned
        recipient_first_name = first_name

    return {
        "full_name": cleaned or raw_name,
        "first_name": first_name,
        "last_name": last_name,
        "recipient_salutation_name": salutation_name,
        "recipient_name": recipient_name,
        "recipient_first_name": recipient_first_name,
        "recipient_title": recipient_title,
        "salutation": salutation_name,
        "salutation_greeting": salutation_greeting,
    }


def _clean_markdown_for_plain_text(text: str) -> str:
    """
    Convert Markdown links [anchor](url) -> anchor (url) and strip bold/italic
    asterisks for a clean plain-text MIME alternative.
    """
    from outreach.mailer import markdown_to_clean_plaintext

    return markdown_to_clean_plaintext(text or "")


def _convert_markdown_body_to_html(markdown_text: str) -> str:
    """
    Convert markdown body to HTML with styled paragraphs, bold highlights, and clickable hyperlinks.
    Ensures markdown links [text](url) become clickable anchor tags in email clients
    and bold highlights **phrase** translate into styled strong tags for skimmability.
    Uses 'nl2br' extension so sign-offs like 'Warm regards,\n{{sender_name}}' break cleanly across lines.
    Includes robust fallback if markdown library is absent.
    """
    text = (markdown_text or "").strip()
    if markdown is not None:
        try:
            raw_html = markdown.markdown(text, extensions=["nl2br"])
        except Exception:
            raw_html = markdown.markdown(text)
        styled = raw_html.replace(
            "<p>",
            '<p style="margin: 0 0 16px 0; font-family: Arial, sans-serif; font-size: 14px; line-height: 1.5; color: #1f2937;">',
        )
        styled = re.sub(
            r'<a\s+href="([^"]+)"(?:\s*target="[^"]*")?>',
            r'<a href="\1" target="_blank" style="color: #1e3a8a; text-decoration: underline; font-weight: 500;">',
            styled,
            flags=re.IGNORECASE,
        )
        styled = re.sub(
            r"<strong>(.*?)</strong>",
            r'<strong style="font-weight: 600; color: #111827;">\1</strong>',
            styled,
            flags=re.IGNORECASE | re.DOTALL,
        )
        return styled

    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
    html_parts = []
    link_pattern = re.compile(r'\[([^\]]+)\]\((https?://[^\s)]+)\)')
    bold_pattern = re.compile(r'\*\*(.*?)\*\*')
    for p in paragraphs:
        escaped_p = html.escape(p).replace("\n", "<br />")
        linked_p = link_pattern.sub(
            r'<a href="\2" target="_blank" style="color: #1e3a8a; text-decoration: underline; font-weight: 500;">\1</a>',
            escaped_p,
        )
        bolded_p = bold_pattern.sub(
            r'<strong style="font-weight: 600; color: #111827;">\1</strong>',
            linked_p,
        )
        html_parts.append(
            f'<p style="margin: 0 0 16px 0; font-family: Arial, sans-serif; font-size: 14px; line-height: 1.5; color: #1f2937;">{bolded_p}</p>'
        )
    return "".join(html_parts)


def _contact_template_context(client, sender_profile, *, email_body="") -> dict[str, str]:
    name_info = parse_contact_name_and_salutation(
        client.contact_person,
        target_type="Industry",
        company=client.company_name or "",
    )
    full_name = name_info["full_name"]
    first_name = name_info["first_name"]
    last_name = name_info["last_name"]
    salutation = name_info["salutation"]
    title = (client.title or "").strip() or name_info["recipient_title"]
    location = ", ".join(
        value for value in (client.city, client.state, client.country) if value
    )
    profile = load_candidate_profile(getattr(settings, "CANDIDATE_PROFILE_PATH", None))
    cv_delivery_mode = resolve_cv_delivery_mode(profile)
    cv_attachment_path = resolve_cv_attachment_path(profile)
    cv_attachment_available = cv_attachment_path.exists() if cv_attachment_path else False
    brochure_drive_url = (
        profile.get("brochure_drive_url")
        or profile.get("cv_drive_url")
        or getattr(settings, "BROCHURE_DRIVE_URL", "")
        or getattr(settings, "CV_DRIVE_URL", "")
        or "https://drive.google.com/file/d/your-brochure-id/view?usp=sharing"
    )
    candidate_linkedin_url = (
        profile.get("linkedin_url")
        or getattr(settings, "LINKEDIN_URL", "")
        or ""
    )
    sender_name = profile.get("sender_name") or sender_profile.get("sender_name") or "Optima Team"
    sender_designation = (
        profile.get("sender_designation")
        or sender_profile.get("sender_role")
        or "Core Team | Sponsorship & Marketing"
    )
    fest_edition = profile.get("fest_edition") or "Optima 2027"
    industry_category = (
        getattr(client, "industry_category", "")
        or getattr(client, "industry", "")
        or "Other"
    )
    association_type = getattr(client, "association_type", "") or "Auto"
    company_notes = getattr(client, "recent_papers_or_products", "") or ""

    context = {
        "first_name": first_name,
        "last_name": last_name,
        "full_name": full_name,
        "contact_person": client.contact_person or full_name,
        "title": title,
        "salutation": salutation,
        "salutation_greeting": name_info["salutation_greeting"],
        "recipient_salutation_name": name_info["recipient_salutation_name"],
        "recipient_name": name_info["recipient_name"],
        "recipient_first_name": name_info["recipient_first_name"],
        "recipient_title": name_info["recipient_title"],
        "company": client.company_name or "",
        "company_name": client.company_name or "",
        "industry_category": industry_category,
        "industry": client.industry or industry_category,
        "association_type": association_type,
        "company_notes": company_notes,
        "research_lab": getattr(client, "research_lab", "") or "",
        "recent_papers_or_products": company_notes,
        "keywords": client.keywords or "",
        "website": client.website or "",
        "linkedin_url": client.linkedin_url or "",
        "city": client.city or "",
        "state": client.state or "",
        "country": client.country or "",
        "location": location,
        "sender_name": sender_name,
        "sender_designation": sender_designation,
        "sender_role": sender_designation,
        "sender_email": sender_profile.get("mailbox_email", "") or profile.get("sender_email", ""),
        "fest_edition": fest_edition,
        "email_body": email_body,
        "brochure_drive_url": brochure_drive_url,
        "cv_drive_url": brochure_drive_url,
        "cv_url": brochure_drive_url,
        "cv_delivery_mode": cv_delivery_mode,
        "cv_attachment_available": str(cv_attachment_available),
        "cv_attachment_path": str(cv_attachment_path) if cv_attachment_path else "",
        "candidate_linkedin_url": candidate_linkedin_url,
        "department": profile.get("department", "Department of Industrial & Systems Engineering"),
        "institution": profile.get("institution", "IIT Kharagpur"),
    }
    return {key.lower(): str(value) for key, value in context.items()}


def _render_campaign_template(template: str, context: dict[str, str]) -> str:
    """Render campaign placeholders or reject unknown names explicitly."""
    if template is None:
        raise CampaignTemplateError("Campaign template is missing.")

    unknown = set()

    def _replace(match):
        key = (match.group(1) or match.group(2)).lower()
        if key not in context:
            unknown.add(key)
            return match.group(0)
        return context[key]

    rendered = _CAMPAIGN_PLACEHOLDER_RE.sub(_replace, str(template))
    if unknown:
        names = ", ".join(sorted(unknown))
        raise CampaignTemplateError(f"Unknown campaign placeholder(s): {names}")
    return rendered.strip()


def _build_email_body(client, campaign):
    """
    Render the campaign body deterministically for a client.

    Invalid templates raise so callers can either stop or use an explicitly
    enabled fallback; raw placeholders are never sent accidentally.
    """
    return _render_campaign_template(
        campaign.email_template,
        _contact_template_context(client, {}),
    )


def get_local_mailbox() -> TeamMember:
    """Return or auto-provision the single local mailbox configuration."""
    from django.contrib.auth.models import User
    from django.core.exceptions import ImproperlyConfigured

    try:
        existing = TeamMember.objects.select_related("user").order_by("pk").first()
    except ImproperlyConfigured:
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute("UPDATE outreach_teammember SET mailbox_app_password = ''")
        existing = TeamMember.objects.select_related("user").order_by("pk").first()

    if existing is not None:
        return existing

    candidate_profile = load_candidate_profile() or {}
    default_name = (candidate_profile.get("candidate_name") or "").strip()
    default_role = (candidate_profile.get("candidate_title") or "").strip()
    default_email = (getattr(settings, "EMAIL_HOST_USER", "") or "").strip()
    default_password = (getattr(settings, "EMAIL_HOST_PASSWORD", "") or "").strip()

    user, _ = User.objects.get_or_create(
        username="local_operator",
        defaults={
            "first_name": default_name.split()[0] if default_name else "Local",
            "last_name": " ".join(default_name.split()[1:]) if len(default_name.split()) > 1 else "",
            "email": default_email,
        },
    )
    profile, created = TeamMember.objects.get_or_create(
        user=user,
        defaults={
            "role": TeamMember.Role.ADMIN,
            "sender_name": default_name,
            "sender_role": default_role,
            "mailbox_email": default_email,
        },
    )
    if created and default_password:
        profile.mailbox_app_password = default_password
        profile.save()
    return profile


def _resolve_sender_profile(user=None):
    """Resolve sender identity + mailbox credentials for the local operator."""
    profile = getattr(user, "profile", None) if (user and getattr(user, "is_authenticated", True)) else None
    if profile is None and user is None:
        profile = get_local_mailbox()

    candidate_profile = load_candidate_profile() or {}
    candidate_name = (candidate_profile.get("candidate_name") or "").strip()
    candidate_role = (candidate_profile.get("candidate_title") or "").strip()

    sender_name = (
        (profile.sender_name.strip() if profile and profile.sender_name else "")
        or (user.get_full_name() if (user and getattr(user, "is_authenticated", False)) else "")
        or (user.username if (user and getattr(user, "is_authenticated", False)) else "")
        or candidate_name
        or "Internship Candidate"
    )
    sender_role = (
        (profile.sender_role.strip() if profile and profile.sender_role else "")
        or candidate_role
        or "Undergraduate Researcher"
    )
    mailbox_email = (
        (profile.mailbox_email.strip() if profile and profile.mailbox_email else "")
        or (user.email if (user and getattr(user, "is_authenticated", False)) else "")
        or (getattr(settings, "EMAIL_HOST_USER", "") or "").strip()
    )
    mailbox_password = (
        (profile.mailbox_app_password if profile else "")
        or (getattr(settings, "EMAIL_HOST_PASSWORD", "") or "").strip()
    )
    smtp_host = getattr(settings, "EMAIL_HOST", "smtp.gmail.com")
    smtp_port = getattr(settings, "EMAIL_PORT", 587)
    imap_host = getattr(settings, "IMAP_HOST", "imap.gmail.com")
    imap_port = int(getattr(settings, "IMAP_PORT", 993))

    return {
        "sender_name": sender_name,
        "sender_role": sender_role,
        "mailbox_email": mailbox_email,
        "mailbox_password": mailbox_password,
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "imap_host": imap_host,
        "imap_port": imap_port,
        "from_header": formataddr((sender_name, mailbox_email)) if mailbox_email else sender_name,
    }


def _validate_sender_profile(sender_profile):
    if not sender_profile["mailbox_email"]:
        return "Mailbox email is not configured for this user."
    if not sender_profile["mailbox_password"]:
        return "Mailbox app password is not configured for this user."
    return None


def _make_outbound_message_id(sender_email: str) -> str:
    """Create a stable RFC-style Message-ID suitable for persistence first."""
    domain = sender_email.rsplit("@", 1)[-1].strip() if "@" in sender_email else None
    return make_msgid(domain=domain or None)


def _build_signature_context(linkedin_url: str = "", sender_profile: dict | None = None) -> dict[str, str]:
    profile = load_candidate_profile(getattr(settings, "CANDIDATE_PROFILE_PATH", None)) or {}
    li_url = (
        linkedin_url
        or profile.get("linkedin_url")
        or getattr(settings, "LINKEDIN_URL", "")
        or ""
    )
    sender_name = (
        profile.get("sender_name")
        or (sender_profile or {}).get("sender_name")
        or "Optima Team"
    )
    sender_designation = (
        profile.get("sender_designation")
        or (sender_profile or {}).get("sender_role")
        or "Core Team | Sponsorship & Marketing"
    )
    sender_email = (
        profile.get("sender_email")
        or (sender_profile or {}).get("mailbox_email")
        or getattr(settings, "EMAIL_HOST_USER", "")
        or "optima@iitkgp.ac.in"
    )
    sender_phone = profile.get("sender_phone") or profile.get("phone") or ""
    website = profile.get("website") or "https://optima.org.in/"
    return {
        "sender_name": sender_name,
        "sender_designation": sender_designation,
        "sender_email": sender_email,
        "sender_phone": sender_phone,
        "website": website,
        "LINKEDIN_URL": li_url,
    }


def _render_signature_html(linkedin_url: str = "", sender_profile: dict | None = None) -> str:
    """Render Optima's two-column HTML signature with cid:optima_logo inline image."""
    ctx = _build_signature_context(linkedin_url=linkedin_url, sender_profile=sender_profile)
    for tpl in ("outreach/signature.html", "signature.html", "templates/signature.html"):
        try:
            return render_to_string(tpl, ctx)
        except Exception:
            continue
    phone_html = f' &nbsp;|&nbsp; <a href="tel:{ctx["sender_phone"]}" style="color: #374151; text-decoration: none;">{ctx["sender_phone"]}</a>' if ctx["sender_phone"] else ""
    li_html = f' &nbsp;|&nbsp; <a href="{ctx["LINKEDIN_URL"]}" style="color: #c2410c; text-decoration: underline;" target="_blank">LinkedIn</a>' if ctx["LINKEDIN_URL"] else ""
    return (
        '<table cellpadding="0" cellspacing="0" border="0" style="margin-top: 20px; font-family: Arial, sans-serif; font-size: 13px; line-height: 1.45; color: #333333; border-collapse: collapse;">'
        '<tr>'
        '<td valign="middle" style="padding-right: 14px; border-right: 2px solid #ea580c;">'
        '<img src="cid:optima_logo" alt="Optima, IIT Kharagpur" width="80" style="display: block; width: 80px; max-width: 80px; height: auto; border: 0;" />'
        '</td>'
        '<td valign="middle" style="padding-left: 14px;">'
        f'<div style="font-size: 15px; font-weight: bold; color: #111827; margin-bottom: 2px;">{ctx["sender_name"]}</div>'
        f'<div style="color: #ea580c; font-weight: 600; font-size: 13px;">{ctx["sender_designation"]}</div>'
        '<div style="color: #4b5563; font-size: 12.5px; margin-bottom: 5px;">Optima | Dept. of Industrial &amp; Systems Engineering, IIT Kharagpur</div>'
        f'<div style="font-size: 12px; color: #374151;"><a href="mailto:{ctx["sender_email"]}" style="color: #c2410c; text-decoration: none;">{ctx["sender_email"]}</a>{phone_html}</div>'
        f'<div style="font-size: 12px; color: #374151; margin-top: 2px;"><a href="{ctx["website"]}" style="color: #c2410c; text-decoration: underline;" target="_blank">optima.org.in</a>{li_html}</div>'
        '</td>'
        '</tr>'
        '</table>'
    )


def _render_signature_text(linkedin_url: str = "", sender_profile: dict | None = None) -> str:
    """Render plain-text fallback Optima signature."""
    ctx = _build_signature_context(linkedin_url=linkedin_url, sender_profile=sender_profile)
    for tpl in ("outreach/signature.txt", "signature.txt", "templates/signature.txt"):
        try:
            return render_to_string(tpl, ctx).strip()
        except Exception:
            continue
    phone_part = f" | Phone: {ctx['sender_phone']}" if ctx["sender_phone"] else ""
    li_part = f" | LinkedIn: {ctx['LINKEDIN_URL']}" if ctx["LINKEDIN_URL"] else ""
    return (
        "--\n"
        f"{ctx['sender_name']}\n"
        f"{ctx['sender_designation']}\n"
        "Optima | Dept. of Industrial & Systems Engineering, IIT Kharagpur\n"
        f"Email: {ctx['sender_email']}{phone_part}\n"
        f"Website: {ctx['website']}{li_part}"
    )


def _send_single_email(
    *,
    recipient_email: str,
    subject: str,
    body: str,
    cc_emails: list[str],
    sender_profile: dict,
    message_id: str | None = None,
    in_reply_to: str = "",
    references: str = "",
    attach_cv: bool | None = None,
    stage: int = 0,
) -> tuple[bool, str]:
    """
    Send one email via SMTP using credentials from Django settings / My Mailbox.
    Appends Optima's two-column HTML signature with embedded logo (CID: <optima_logo>),
    provides a clean plain-text fallback, and enforces automated brochure delivery:
      - Stage 0 (Initial Pitch): Attaches cached Sponsorship Brochure PDF as
        `Optima_IITKGP_Association_Proposal.pdf` (zero body links).
      - Stages 1, 2, 3 (Follow-ups): Skips PDF attachment; sends inline Drive link only.
    """
    sender = sender_profile["mailbox_email"]
    password = sender_profile["mailbox_password"]
    smtp_host = sender_profile["smtp_host"]
    smtp_port = sender_profile["smtp_port"]

    if not sender or not password:
        return False, "Mailbox email or app password is not configured for this user."

    try:
        profile = load_candidate_profile(getattr(settings, "CANDIDATE_PROFILE_PATH", None))
        linkedin_url = profile.get("linkedin_url") or getattr(settings, "LINKEDIN_URL", "")

        # Automated Brochure Delivery Rule:
        # Stage 0: Attach Optima_IITKGP_Association_Proposal.pdf
        # Stages 1-3: Skip PDF attachment (inline Google Drive link only)
        if attach_cv is not None:
            should_attach_brochure = bool(attach_cv)
        else:
            should_attach_brochure = (int(stage) == 0)

        pdf_attachment_part = None

        if should_attach_brochure:
            from outreach.utils.brochure_loader import (
                BROCHURE_ATTACHMENT_FILENAME,
                download_and_cache_brochure,
            )
            pdf_bytes = None
            try:
                _, pdf_bytes = download_and_cache_brochure(force_refresh=False)
            except Exception as brochure_exc:
                logger.warning("Could not load cached Optima brochure PDF: %s", brochure_exc)
                brochure_path = resolve_cv_attachment_path(profile)
                if brochure_path and brochure_path.exists():
                    try:
                        with open(brochure_path, "rb") as fh:
                            pdf_bytes = fh.read()
                    except Exception as read_exc:
                        logger.warning("Could not read fallback brochure PDF at %s: %s", brochure_path, read_exc)

            if pdf_bytes:
                pdf_attachment_part = MIMEApplication(pdf_bytes, _subtype="pdf")
                pdf_attachment_part.add_header(
                    "Content-Disposition",
                    "attachment",
                    filename=BROCHURE_ATTACHMENT_FILENAME,
                )
            else:
                logger.warning("Brochure attachment enabled (Stage 0) but no valid PDF binary could be resolved.")

        # Plain-text body with Optima fallback signature appended post-generation
        plain_sig = _render_signature_text(linkedin_url, sender_profile=sender_profile)
        clean_plain_body = _clean_markdown_for_plain_text(body)
        if "optima.org.in" not in clean_plain_body.lower():
            plain_body_full = f"{clean_plain_body.rstrip()}\n\n{plain_sig}"
        else:
            plain_body_full = clean_plain_body

        # HTML body with markdown converted to HTML and Optima CID signature appended
        html_body_content = _convert_markdown_body_to_html(body)
        html_sig = _render_signature_html(linkedin_url, sender_profile=sender_profile)
        html_body_full = f"<div style=\"font-family: Arial, sans-serif;\">{html_body_content}{html_sig}</div>"

        msg_alt = MIMEMultipart("alternative")
        msg_alt.attach(MIMEText(plain_body_full, "plain", "utf-8"))
        msg_alt.attach(MIMEText(html_body_full, "html", "utf-8"))

        msg_related = MIMEMultipart("related")
        msg_related.attach(msg_alt)

        # Attach CID inline Optima logo (assets/optima_logo.png with clean fallback)
        logo_candidates = [
            settings.BASE_DIR / "assets" / "optima_logo.png",
            Path(getattr(settings, "SIGNATURE_LOGO_PATH", "") or (settings.BASE_DIR / "assets" / "signature_logo.png")),
            settings.BASE_DIR / "assets" / "signature_logo.png",
        ]
        logo_path = next((p for p in logo_candidates if p and p.exists()), None)
        if logo_path is not None:
            with open(logo_path, "rb") as f:
                img_data = f.read()
            subtype = "png" if logo_path.suffix.lower() == ".png" else "jpeg"
            img_part = MIMEImage(img_data, _subtype=subtype)
            img_part.add_header("Content-ID", "<optima_logo>")
            img_part.add_header("Content-Disposition", "inline", filename=logo_path.name)
            msg_related.attach(img_part)

        if pdf_attachment_part is not None:
            msg_root = MIMEMultipart("mixed")
            msg_root.attach(msg_related)
            msg_root.attach(pdf_attachment_part)
        else:
            msg_root = msg_related

        msg_root["Subject"] = subject
        msg_root["From"] = sender_profile["from_header"]
        msg_root["To"] = recipient_email
        msg_root["Message-ID"] = message_id or _make_outbound_message_id(sender)
        msg_root["X-Mailer"] = "OptimaOutreach-by-MehulGoel"
        if in_reply_to:
            msg_root["In-Reply-To"] = in_reply_to
        if references:
            msg_root["References"] = references
        if cc_emails:
            msg_root["Cc"] = ", ".join(cc_emails)

        timeout = _bounded_int_setting("SMTP_TIMEOUT_SECONDS", 30, 1, 120)
        use_ssl = _bool_setting("EMAIL_USE_SSL", False)
        smtp_class = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
        with smtp_class(smtp_host, smtp_port, timeout=timeout) as server:
            server.ehlo()
            if _bool_setting("EMAIL_USE_TLS", True) and not use_ssl:
                server.starttls()
            server.login(sender, password)
            all_recipients = [recipient_email] + cc_emails
            server.send_message(msg_root, from_addr=sender, to_addrs=all_recipients)

        return True, "Sent"

    except smtplib.SMTPAuthenticationError:
        return False, "SMTP authentication failed — check this user's mailbox app password"
    except smtplib.SMTPConnectError as exc:
        return False, f"Could not connect to SMTP server: {exc}"
    except smtplib.SMTPRecipientsRefused:
        return False, f"Recipient address refused by server: {recipient_email}"
    except (socket.timeout, TimeoutError):
        return False, f"SMTP operation timed out after {timeout} seconds"
    except Exception as exc:  # noqa: BLE001
        return False, f"Unexpected SMTP error: {exc}"


# ---------------------------------------------------------------------------
# Fallback static template (used when GOOGLE_CLOUD_PROJECT is not set or API fails)
# ---------------------------------------------------------------------------
_DEFAULT_SUBJECT_TPL = "Partnership Opportunity: Optima 2027, IIT Kharagpur | {{company}}"


def format_dynamic_subject(
    subject: str,
    *,
    target_type: str = "Industry",
    industry: str = "",
    recent_work: str = "",
    company: str = "",
) -> str:
    """
    Corporate sponsorship subject sanitizer for Optima, IIT Kharagpur.
    Strips leftover [Brand]/[Company] brackets and em-dashes, falling back to:
      'Partnership Opportunity: Optima 2027, IIT Kharagpur | {company}'
    """
    from .generator import sanitize_subject_line

    return sanitize_subject_line(subject, industry, company=company)


_DEFAULT_BODY_TPL = """Dear {contact_person},

I am {sender_name}, {sender_role} at **Optima 2027, IIT Kharagpur** (Department of Industrial & Systems Engineering). We would love to explore a customized campus partnership with {company} in the {industry} sector.

I have attached the Optima association brochure for your review. Would you be open to a quick 10-15 minute call this week?

Warm regards,
{sender_name}
"""


def _build_default_body(client, sender_profile):
    """Render the built-in fallback email body for a client."""
    parts = client.contact_person.split()
    first_name = parts[0] if parts else "there"
    return _DEFAULT_BODY_TPL.format(
        sender_name=sender_profile.get("sender_name", ""),
        sender_role=sender_profile.get("sender_role", ""),
        contact_person=client.contact_person or first_name,
        first_name=first_name,
        industry=client.industry or "Technology & Engineering",
        company=client.company_name,
    )


# ---------------------------------------------------------------------------
# Gemini AI email generation
# ---------------------------------------------------------------------------


_EMAIL_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "subject": {
            "type": "string",
            "description": (
                "Sharp, brand-specific corporate sponsorship subject line under 65 characters "
                "tailored to the target company and industry for Optima, IIT Kharagpur. "
                "For follow-ups: strictly prepend 'Re: ' to the previously sent email subject."
            ),
        },
        "body": {
            "type": "string",
            "description": "The email body in markdown/plain text without raw markdown header tags.",
        },
    },
    "required": ["subject", "body"],
    "additionalProperties": False,
}


def _gemini_frontier_model_name() -> str:
    return getattr(settings, "GEMINI_FRONTIER_MODEL", "")


def _gemini_lite_model_name() -> str:
    return getattr(settings, "GEMINI_LITE_MODEL", "")


def _gemini_model_name() -> str:
    return _gemini_frontier_model_name()


def _new_gemini_client(project: str | None = None, location: str | None = None):
    """Initialize Vertex AI client strictly via Application Default Credentials (ADC)."""
    resolved_project = (project or _get_vertex_project()).strip()
    resolved_location = (location or _get_vertex_location()).strip() or "us-central1"
    if not resolved_project:
        raise RuntimeError(
            "GOOGLE_CLOUD_PROJECT is not configured. Set GOOGLE_CLOUD_PROJECT in .env "
            "and run `gcloud auth application-default login`."
        )
    timeout_ms = _bounded_int_setting(
        "GEMINI_REQUEST_TIMEOUT_SECONDS", 60, 1, 120
    ) * 1000
    return genai.Client(
        vertexai=True,
        project=resolved_project,
        location=resolved_location,
        http_options=types.HttpOptions(timeout=timeout_ms),
    )


def _is_retryable_gemini_error(exc: BaseException) -> bool:
    code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if callable(code):
        try:
            code = code()
        except TypeError:
            code = None
    if code in {408, 409, 429, 500, 502, 503, 504}:
        return True
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "429",
            "rate limit",
            "resource exhausted",
            "temporarily unavailable",
            "deadline exceeded",
            "timed out",
            "timeout",
            "connection reset",
            "internal server error",
            "service unavailable",
        )
    )


def _generate_content_with_retry(ai_client, *, model: str, contents: str, config):
    """Call Gemini with a bounded retry budget and capped exponential backoff."""
    max_attempts = _bounded_int_setting("GEMINI_MAX_RETRIES", 3, 1, 5)
    try:
        base_delay = float(getattr(settings, "GEMINI_RETRY_BASE_SECONDS", 0.5))
    except (TypeError, ValueError):
        base_delay = 0.5
    base_delay = max(0.0, min(base_delay, 5.0))

    for attempt in range(1, max_attempts + 1):
        try:
            return ai_client.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            )
        except Exception as exc:
            if attempt >= max_attempts or not _is_retryable_gemini_error(exc):
                raise
            delay = min(base_delay * (2 ** (attempt - 1)), 5.0)
            logger.warning(
                "Retryable Gemini error (attempt %d/%d): %s",
                attempt,
                max_attempts,
                _sanitize_generation_error(exc),
            )
            if delay:
                time.sleep(delay)

    raise RuntimeError("Gemini retry loop exited unexpectedly")


def _parse_structured_email_response(response) -> tuple[str, str]:
    parsed = getattr(response, "parsed", None)
    if hasattr(parsed, "model_dump"):
        parsed = parsed.model_dump()
    if not isinstance(parsed, dict):
        raw = (getattr(response, "text", "") or "").strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I).strip()
        try:
            parsed = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            # Fallback regex extraction for outermost JSON object if model outputs surrounding commentary
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if match:
                try:
                    parsed = json.loads(match.group(0))
                except Exception:
                    raise ValueError("Gemini returned invalid structured email JSON") from exc
            else:
                raise ValueError("Gemini returned invalid structured email JSON") from exc

    subject = parsed.get("subject")
    body = parsed.get("body")
    if not isinstance(subject, str) or not isinstance(body, str):
        raise ValueError("Gemini response must contain string subject and body fields")
    subject = " ".join(subject.splitlines()).strip()
    body = body.strip()
    if not subject or not body:
        raise ValueError("Gemini returned an empty subject or body")
    return subject[:998], body


def _campaign_rendered_parts(client, sender_profile, campaign, *, email_body=""):
    context = _contact_template_context(
        client,
        sender_profile,
        email_body=email_body,
    )
    subject_template = (
        getattr(campaign, "subject_template", "") or _DEFAULT_SUBJECT_TPL
    )
    subject = _render_campaign_template(subject_template, context)
    body = _render_campaign_template(campaign.email_template, context)
    if not subject or not body:
        raise CampaignTemplateError("Rendered campaign subject/body is empty.")
    return subject[:998], body


def _static_campaign_insert(client) -> str:
    return (
        f"We'd love to explore how our data-driven consulting could support "
        f"{client.company_name}'s goals in {client.industry}. Could we schedule "
        "a brief call to discuss this?"
    )


def _fallback_generation(client, sender_profile, campaign, error) -> EmailGenerationResult:
    diagnostic = _sanitize_generation_error(error)
    if not _bool_setting("ALLOW_STATIC_EMAIL_FALLBACK", False):
        return EmailGenerationResult("", "", "failed", diagnostic)

    if campaign is not None:
        try:
            subject, body = _campaign_rendered_parts(
                client,
                sender_profile,
                campaign,
                email_body=_static_campaign_insert(client),
            )
            return EmailGenerationResult(
                subject,
                body,
                OutboundEmail.GenerationMode.CAMPAIGN_TEMPLATE,
                diagnostic,
            )
        except CampaignTemplateError as template_exc:
            diagnostic = _sanitize_generation_error(
                f"{diagnostic}; campaign template: {template_exc}"
            )
            return EmailGenerationResult("", "", "failed", diagnostic)

    return EmailGenerationResult(
        _render_campaign_template(_DEFAULT_SUBJECT_TPL, _contact_template_context(client, sender_profile)),
        _build_default_body(client, sender_profile),
        OutboundEmail.GenerationMode.STATIC_TEMPLATE,
        diagnostic,
    )


def _initial_email_prompt(
    client,
    sender_profile,
    campaign,
    *,
    include_candidate_context: bool = True,
) -> tuple[str, str]:
    from .prompt_registry import UNIFIED_TRACK

    context = _contact_template_context(client, sender_profile)
    expected_subject = format_dynamic_subject(
        "",
        company=client.company_name,
        industry=context.get("industry_category", ""),
    )

    contact_data = {
        "contact_name": context["full_name"],
        "designation": context["title"] or "Brand & Partnerships Lead",
        "recipient_name": context["recipient_name"],
        "company": context["company"],
        "industry_category": context.get("industry_category", "Other"),
        "industry_subsector": context["industry"],
        "association_type": context.get("association_type", "Auto"),
        "company_notes": context.get("company_notes", "") or "N/A",
        "keywords": context["keywords"] or "N/A",
        "website": context["website"] or "N/A",
        "linkedin": context["linkedin_url"] or "N/A",
        "location": context["location"] or "N/A",
    }

    profile_path = getattr(settings, "CANDIDATE_PROFILE_PATH", None)
    profile = load_candidate_profile(profile_path)
    tier1 = build_tier1_candidate_context(contact_data, profile=profile, top_k=3)

    system_inst = ""
    if campaign and getattr(campaign, "system_prompt", "").strip():
        system_inst = campaign.system_prompt.strip()
    else:
        system_inst = get_active_system_prompt(UNIFIED_TRACK, stage=0)

    replacements = {
        "{{sender_name}}": context.get("sender_name", "Optima Team"),
        "{{sender_designation}}": context.get("sender_designation", "Core Team | Sponsorship & Marketing"),
        "{{fest_edition}}": context.get("fest_edition", "Optima 2027"),
        "{{company}}": context.get("company", ""),
        "{{industry_category}}": context.get("industry_category", "Other"),
        "{{association_type}}": context.get("association_type", "Auto"),
        "{{recipient_name}}": context.get("recipient_name", "there"),
        "{{first_name}}": context.get("first_name", "there"),
        "{{past_sponsors_context}}": tier1.get("past_sponsors_context", ""),
        "{{optima_overview}}": tier1.get("core_bio", ""),
    }
    for token, val in replacements.items():
        system_inst = system_inst.replace(token, str(val))

    optima_section = ""
    if include_candidate_context and tier1.get("formatted_context"):
        optima_section = f"\n\nOPTIMA FEST CONTEXT (TIER 1):\n{tier1['formatted_context']}"

    prompt = (
        f"{system_inst}\n\n"
        f"TARGET CORPORATE SPONSOR DATA:\n{json.dumps(contact_data, ensure_ascii=False, sort_keys=True)}"
        f"{optima_section}\n\n"
        f"STRICT STAGE 0 EXECUTION RULES:\n"
        f"- Use Google Search grounding on {context['company']} ({context.get('industry_category', 'Other')}) to adapt the partnership pitch.\n"
        f"- Mention that the Optima association brochure is attached for review. Do NOT include any hyperlinks or URLs in the Stage 0 body.\n"
        f"- Sign off strictly with:\nWarm regards,\n{context['sender_name']}\n"
        f"- Output strictly valid JSON with string fields 'subject' and 'body'."
    )
    return prompt, expected_subject


def _generate_initial_email_result(
    client,
    sender_profile,
    campaign=None,
    *,
    planned_batch_size: int = 0,
) -> EmailGenerationResult:
    if not _is_vertex_configured():
        return _fallback_generation(
            client,
            sender_profile,
            campaign,
            "Vertex AI is not configured (GOOGLE_CLOUD_PROJECT is missing).",
        )

    try:
        ai_client = _new_gemini_client()
        model_name = _gemini_frontier_model_name()
        logger.info("[LLM] Calling %s for initial_outreach_generation", model_name)
        batch_cache_manager.record_call_and_check_threshold()
        cache_name = None
        if _bool_setting("VERTEX_CONTEXT_CACHE_ENABLED", True):
            min_batch = _bounded_int_setting("VERTEX_CONTEXT_CACHE_MIN_BATCH", 30, 1, 500)
            ttl_sec = _bounded_int_setting("VERTEX_CONTEXT_CACHE_TTL_SECONDS", 900, 60, 3600)
            if batch_cache_manager.should_enable_batch_cache(
                planned_batch_size, threshold=min_batch
            ):
                cache_name = batch_cache_manager.get_or_create_batch_cache(
                    ai_client,
                    model=model_name,
                    system_instruction=(
                        "Write crisp, personalized Optima IIT Kharagpur corporate sponsorship emails "
                        "and return only JSON with subject and body fields."
                    ),
                    planned_batch_size=planned_batch_size,
                    ttl_seconds=ttl_sec,
                )

        prompt, _ = _initial_email_prompt(
            client,
            sender_profile,
            campaign,
            include_candidate_context=(cache_name is None),
        )

        # Stage 0 uses GEMINI_FRONTIER_MODEL with live Google Search grounding
        try:
            config_kwargs = {
                "temperature": 0.35,
                "max_output_tokens": 2048,
                "tools": [types.Tool(google_search=types.GoogleSearch())],
                "thinking_config": types.ThinkingConfig(thinking_level="LOW"),
            }
            if cache_name:
                config_kwargs["cached_content"] = cache_name
            response = _generate_content_with_retry(
                ai_client,
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(**config_kwargs),
            )
        except Exception as search_exc:
            logger.warning("Stage 0 Google Search grounding failed (%s), falling back to JSON schema config.", search_exc)
            config_kwargs = {
                "temperature": 0.35,
                "max_output_tokens": 2048,
                "response_mime_type": "application/json",
                "response_json_schema": _EMAIL_RESPONSE_SCHEMA,
            }
            if cache_name:
                config_kwargs["cached_content"] = cache_name
            response = _generate_content_with_retry(
                ai_client,
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(**config_kwargs),
            )

        subject, body = _parse_structured_email_response(response)
        context = _contact_template_context(client, sender_profile)
        body = _render_campaign_template(body, context)

        from .generator import sanitize_subject_line, sanitize_humanized_copy

        subject = sanitize_subject_line(
            subject,
            company=client.company_name,
            fest_edition=context.get("fest_edition", "Optima 2027"),
        )
        subject = _render_campaign_template(subject, context)

        if campaign is not None and re.search(
            r"\{\{\s*email_body\s*\}\}|(?<!\{)\{\s*email_body\s*\}(?!\})",
            campaign.email_template,
            flags=re.I,
        ):
            _, body = _campaign_rendered_parts(
                client,
                sender_profile,
                campaign,
                email_body=body,
            )

        body = sanitize_humanized_copy(
            body,
            sender_name=context.get("sender_name", "Optima Team"),
            strip_links=True,
        )

        return EmailGenerationResult(
            subject,
            body,
            OutboundEmail.GenerationMode.AI,
        )
    except Exception as exc:
        logger.warning(
            "Gemini generation failed for client %s (%s): %s",
            client.pk,
            client.company_name,
            _sanitize_generation_error(exc),
        )
        return _fallback_generation(client, sender_profile, campaign, exc)


def check_gemini_connection() -> dict[str, object]:
    """Perform one minimal, bounded Vertex AI ADC request without exposing credentials."""
    project = _get_vertex_project()
    model_name = _gemini_lite_model_name()
    if not project:
        return {
            "ok": False,
            "model": model_name,
            "error": "GOOGLE_CLOUD_PROJECT is not configured.",
        }
    try:
        client = _new_gemini_client()
        logger.info("[LLM] Calling %s for health_check", model_name)
        response = client.models.generate_content(
            model=model_name,
            contents="Reply with exactly: OK",
            config=types.GenerateContentConfig(
                temperature=0,
                max_output_tokens=10,
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        if "OK" not in (getattr(response, "text", "") or "").upper():
            raise ValueError("Unexpected Gemini health-check response")
        return {"ok": True, "model": model_name, "error": ""}
    except Exception as exc:
        return {
            "ok": False,
            "model": model_name,
            "error": _sanitize_generation_error(exc),
        }


def _google_search_snippets(ai_client, model_name, company, industry, website):
    """
    Use Gemini with Google Search grounding to pull live context about a company.
    Returns a short research summary string.
    """
    try:
        from google.genai import types

        search_tool = types.Tool(google_search=types.GoogleSearch())
        research_prompt = (
            f"Research the company '{company}' in the {industry} industry. "
            f"Their website is {website or 'unknown'}. "
            f"Write a concise 3-4 sentence summary of what they do, their mission, "
            f"key products/services, and any notable achievements or recent news."
        )
        response = ai_client.models.generate_content(
            model=model_name,
            contents=research_prompt,
            config=types.GenerateContentConfig(tools=[search_tool]),
        )
        return response.text.strip()
    except Exception as exc:
        logger.warning("Google Search grounding failed for %s: %s", company, exc)
        return ""


def _generate_ai_email(client, sender_profile, campaign=None) -> tuple[str, str]:
    """
    Generate a personalised subject + body for *client* using Vertex AI Gemini (ADC).
    Returns (subject, body).
    """
    result = _generate_initial_email_result(client, sender_profile, campaign)
    if not result.can_send:
        raise EmailGenerationError(result.error)
    return result.subject, result.body


def _eligible_initial_clients(triggering_user, campaign):
    clients = Client.objects.filter(
        Q(status__in=[Client.Status.NOT_CONTACTED, Client.Status.DRAFT_GENERATED])
        | Q(status__iexact="Sending", last_contacted_at__isnull=True)
    )
    target = (campaign.target_industry or "").strip() if campaign else ""
    if target and target.casefold() not in {"all", "any", "*"}:
        clients = clients.filter(industry__iexact=target)
    return clients.order_by("pk")


def _save_run(run, **values):
    if not run:
        return
    for field, value in values.items():
        setattr(run, field, value)
    run.save(update_fields=list(values))


def _release_initial_claim(client_id, *, status=Client.Status.NOT_CONTACTED):
    Client.objects.filter(pk=client_id, status=Client.Status.SENDING).update(
        status=status,
        send_claimed_at=None,
        send_claimed_by=None,
    )


@shared_task(bind=True, name="outreach.send_automated_pings")
def send_automated_pings(
    self,
    campaign_id: int | None = None,
    triggered_by_user_id: int | None = None,
    run_id: int | None = None,
):
    """Send a campaign with ownership scoping, claims, and a durable audit trail."""
    from django.contrib.auth.models import User

    run = CampaignRun.objects.filter(pk=run_id).first() if run_id else None
    triggering_user = User.objects.filter(pk=triggered_by_user_id).first()
    campaign = None
    if campaign_id is not None:
        campaign = OutreachCampaign.objects.filter(pk=campaign_id).first()
        if campaign is None:
            error = f"Campaign {campaign_id} no longer exists."
            _save_run(
                run,
                status=CampaignRun.RunStatus.FAILED,
                current_step="validation",
                error_message=error,
                finished_at=timezone.now(),
            )
            return {"status": "error", "sent": 0, "failed": 0, "error": error}

    sender_profile = _resolve_sender_profile(triggering_user)
    sender_error = _validate_sender_profile(sender_profile)
    if sender_error:
        _save_run(
            run,
            status=CampaignRun.RunStatus.FAILED,
            current_step="mailbox setup",
            error_message=sender_error,
            finished_at=timezone.now(),
        )
        return {"status": "error", "sent": 0, "failed": 0, "error": sender_error}

    # Verify and cache CV PDF for initial outreach
    from outreach.utils.cv_loader import download_and_cache_cv, DriveDownloadError
    try:
        download_and_cache_cv(force_refresh=False)
    except DriveDownloadError as drive_err:
        error_msg = f"Outreach campaign stopped: Google Drive CV could not be fetched. {drive_err.message}. {drive_err.diagnosis}"
        logger.error(error_msg)
        _save_run(
            run,
            status=CampaignRun.RunStatus.FAILED,
            current_step="cv_verification",
            error_message=error_msg,
            finished_at=timezone.now(),
        )
        return {"status": "error", "sent": 0, "failed": 0, "error": error_msg}
    except Exception as exc:
        logger.warning("CV pre-flight check encountered warning: %s", exc)

    cc_emails = [
        value.strip()
        for value in getattr(settings, "OUTREACH_CC_EMAILS", "").split(",")
        if value.strip()
    ]
    run_log = []
    sent_count = failed_count = fallback_count = 0

    try:
        # Recover only abandoned claims. Active runs keep their ownership.
        stale_before = timezone.now() - timedelta(
            minutes=_bounded_int_setting("SEND_CLAIM_TIMEOUT_MINUTES", 30, 5, 1440)
        )
        Client.objects.filter(
            status=Client.Status.SENDING,
            send_claimed_at__lt=stale_before,
        ).update(
            status=Client.Status.NOT_CONTACTED,
            send_claimed_at=None,
            send_claimed_by=None,
        )

        with transaction.atomic():
            candidates = list(
                _eligible_initial_clients(triggering_user, campaign)
                .select_for_update()
            )
            candidate_ids = [client.pk for client in candidates]
            if candidate_ids:
                update_values = {
                    "status": Client.Status.SENDING,
                    "send_claimed_at": timezone.now(),
                    "send_claimed_by": run,
                }
                if triggering_user:
                    # A shared contact becomes owned when a member claims it.
                    Client.objects.filter(
                        pk__in=candidate_ids, assigned_to__isnull=True
                    ).update(assigned_to=triggering_user)
                Client.objects.filter(pk__in=candidate_ids).update(**update_values)

        _save_run(run, total=len(candidates), processed=0, current_step="starting")
        if not candidates:
            _save_run(
                run,
                status=CampaignRun.RunStatus.COMPLETED,
                current_step="done",
                finished_at=timezone.now(),
            )
            return {"status": "ok", "sent": 0, "failed": 0, "skipped": 0}

        for index, client in enumerate(candidates, start=1):
            with transaction.atomic():
                locked_client = Client.objects.select_for_update().filter(pk=client.pk).first()
                if not locked_client:
                    continue
                client = locked_client
                if (
                    client.status in [
                        "SENT",
                        "Sent",
                        Client.Status.INITIAL_SENT,
                        Client.Status.PINGED,
                        Client.Status.FOLLOWUP_SENT,
                        "Followup Sent",
                        Client.Status.REPLIED,
                    ]
                    or (
                        client.last_contacted_at
                        and (timezone.now() - client.last_contacted_at) < timedelta(minutes=10)
                    )
                ):
                    _release_initial_claim(client.pk, status=Client.Status.PINGED)
                    run_log.append(
                        {"company": client.company_name, "status": "skipped", "detail": "Already sent or recently dispatched"}
                    )
                    _save_run(run, processed=index, log=run_log)
                    continue
            _save_run(
                run,
                current_company=client.company_name,
                current_step="generating",
                processed=index - 1,
            )
            idempotency_key = f"initial:{client.pk}"
            existing = OutboundEmail.objects.filter(
                idempotency_key=idempotency_key
            ).first()
            if existing and existing.status == OutboundEmail.DeliveryStatus.SENT:
                _release_initial_claim(client.pk, status=Client.Status.PINGED)
                run_log.append(
                    {"company": client.company_name, "status": "skipped", "detail": "Already sent"}
                )
                _save_run(run, processed=index, log=run_log)
                continue
            if (
                existing
                and existing.status == OutboundEmail.DeliveryStatus.PENDING
                and existing.attempt_count > 0
            ):
                existing.status = OutboundEmail.DeliveryStatus.UNKNOWN
                existing.last_error = (
                    "A prior SMTP attempt did not record a final result; manual review is required."
                )
                existing.save(update_fields=["status", "last_error"])
                failed_count += 1
                _release_initial_claim(client.pk)
                run_log.append(
                    {
                        "company": client.company_name,
                        "email": client.email,
                        "status": "failed",
                        "detail": existing.last_error,
                    }
                )
                _save_run(run, processed=index, failed=failed_count, log=run_log)
                continue

            if (
                client.draft_subject
                and client.draft_body
                and campaign is None
            ):
                generation = EmailGenerationResult(
                    client.draft_subject,
                    client.draft_body,
                    OutboundEmail.GenerationMode.AI,
                )
            else:
                generation = _generate_initial_email_result(
                    client,
                    sender_profile,
                    campaign,
                    planned_batch_size=len(candidates),
                )
            if generation.mode != OutboundEmail.GenerationMode.AI:
                fallback_count += int(generation.can_send)

            message_id = existing.message_id if existing else _make_outbound_message_id(
                sender_profile["mailbox_email"]
            )
            with transaction.atomic():
                locked_client = Client.objects.select_for_update().filter(pk=client.pk).first()
                locked_existing = OutboundEmail.objects.select_for_update().filter(idempotency_key=idempotency_key).first()
                if (
                    (locked_client and (
                        locked_client.status in [
                            "SENT",
                            "Sent",
                            Client.Status.INITIAL_SENT,
                            Client.Status.PINGED,
                            Client.Status.FOLLOWUP_SENT,
                            "Followup Sent",
                            Client.Status.REPLIED,
                        ]
                        or (
                            locked_client.last_contacted_at
                            and (timezone.now() - locked_client.last_contacted_at) < timedelta(minutes=10)
                        )
                    ))
                    or (locked_existing and (
                        locked_existing.status == OutboundEmail.DeliveryStatus.SENT
                        or locked_existing.attempt_count > 0
                    ))
                ):
                    run_log.append(
                        {"company": client.company_name, "status": "skipped", "detail": "Duplicate dispatch blocked"}
                    )
                    _save_run(run, processed=index, log=run_log)
                    continue

                outbound, _ = OutboundEmail.objects.update_or_create(
                    idempotency_key=idempotency_key,
                    defaults={
                        "client": client,
                        "campaign": campaign,
                        "campaign_run": run,
                        "team_member": triggering_user,
                        "recipient": client.email,
                        "subject": generation.subject,
                        "body": generation.body,
                        "message_id": message_id,
                        "generation_mode": (
                            generation.mode
                            if generation.can_send
                            else OutboundEmail.GenerationMode.FAILED
                        ),
                        "generation_error": generation.error,
                        "status": OutboundEmail.DeliveryStatus.PENDING,
                        "last_error": "",
                    },
                )

                if not generation.can_send:
                    failed_count += 1
                    outbound.status = OutboundEmail.DeliveryStatus.FAILED
                    outbound.last_error = generation.error
                    outbound.save(update_fields=["status", "last_error"])
                    _release_initial_claim(client.pk)
                    run_log.append(
                        {
                            "company": client.company_name,
                            "email": client.email,
                            "status": "failed",
                            "detail": f"Personalization failed: {generation.error}",
                        }
                    )
                    _save_run(
                        run,
                        processed=index,
                        sent=sent_count,
                        failed=failed_count,
                        fallback_count=fallback_count,
                        log=run_log,
                    )
                    continue

                _save_run(run, current_step="sending")
                outbound.attempt_count += 1
                outbound.save(update_fields=["attempt_count"])

            if generation.can_send:
                success, message = _send_single_email(
                    recipient_email=client.email,
                    subject=generation.subject,
                    body=generation.body,
                    cc_emails=cc_emails,
                    sender_profile=sender_profile,
                    message_id=message_id,
                    stage=0,
                    attach_cv=True,
                )
                if success:
                    sent_at = timezone.now()
                    outbound.status = OutboundEmail.DeliveryStatus.SENT
                    outbound.sent_at = sent_at
                    outbound.last_error = ""
                    outbound.save(update_fields=["status", "sent_at", "last_error"])
                    initial_due = sent_at + timedelta(days=3)
                    Client.objects.filter(pk=client.pk).update(
                        status=Client.Status.INITIAL_SENT,
                        initial_sent_at=sent_at,
                        last_contacted_at=sent_at,
                        last_message_id=message_id,
                        followup_stage=Client.FollowupStage.INITIAL,
                        next_followup_due_at=initial_due,
                        next_followup_at=initial_due,
                        send_claimed_at=None,
                        send_claimed_by=None,
                    )
                    ActionLog.objects.create(
                        team_member=triggering_user,
                        client=client,
                        campaign=campaign,
                        outbound_email=outbound,
                        notes=(
                            f"Initial outreach ({generation.mode}). "
                            f"Subject: {generation.subject}"
                        ),
                    )
                    sent_count += 1
                    run_log.append(
                        {
                            "company": client.company_name,
                            "email": client.email,
                            "status": "sent",
                            "generation_mode": generation.mode,
                        }
                    )
                else:
                    failed_count += 1
                    outbound.status = OutboundEmail.DeliveryStatus.FAILED
                    outbound.last_error = _sanitize_generation_error(message)
                    outbound.save(update_fields=["status", "last_error"])
                    _release_initial_claim(client.pk)
                    run_log.append(
                        {
                            "company": client.company_name,
                            "email": client.email,
                            "status": "failed",
                            "detail": message,
                        }
                    )

            _save_run(
                run,
                processed=index,
                sent=sent_count,
                failed=failed_count,
                fallback_count=fallback_count,
                log=run_log,
            )
            if not getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False) and index < len(candidates):
                time.sleep(2)

        _save_run(
            run,
            status=CampaignRun.RunStatus.COMPLETED,
            current_step="done",
            current_company="",
            finished_at=timezone.now(),
        )
        return {
            "status": "ok",
            "campaign": campaign.name if campaign else "default",
            "sent": sent_count,
            "failed": failed_count,
            "fallback_count": fallback_count,
            "run_id": run.pk if run else None,
        }
    except Exception as exc:
        diagnostic = _sanitize_generation_error(exc)
        logger.exception("Campaign run %s failed", run.pk if run else "untracked")
        _save_run(
            run,
            status=CampaignRun.RunStatus.FAILED,
            current_step="failed",
            error_message=diagnostic,
            finished_at=timezone.now(),
        )
        if run:
            Client.objects.filter(
                status=Client.Status.SENDING, send_claimed_by=run
            ).update(
                status=Client.Status.NOT_CONTACTED,
                send_claimed_at=None,
                send_claimed_by=None,
            )
        return {
            "status": "error",
            "sent": sent_count,
            "failed": failed_count,
            "error": diagnostic,
        }


# ---------------------------------------------------------------------------
# IMAP Reply Scanning
# ---------------------------------------------------------------------------


def _decode_mime_header(raw):
    """Decode a MIME-encoded email header into a plain string."""
    if not raw:
        return ""
    parts = decode_header(raw)
    decoded = []
    for data, charset in parts:
        if isinstance(data, bytes):
            decoded.append(data.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(data)
    return "".join(decoded)


def _extract_text_body(msg):
    """Extract the plain-text body from an email.message.Message object."""
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            if ct == "text/plain" and part.get("Content-Disposition") != "attachment":
                payload = part.get_payload(decode=True)
                charset = part.get_content_charset() or "utf-8"
                return payload.decode(charset, errors="replace")
        # Fallback: try text/html
        for part in msg.walk():
            ct = part.get_content_type()
            if ct == "text/html" and part.get("Content-Disposition") != "attachment":
                payload = part.get_payload(decode=True)
                charset = part.get_content_charset() or "utf-8"
                return payload.decode(charset, errors="replace")
    else:
        payload = msg.get_payload(decode=True)
        charset = msg.get_content_charset() or "utf-8"
        if payload:
            return payload.decode(charset, errors="replace")
    return ""


def _analyze_reply_sentiment(reply_text, company_name):
    """
    Use Vertex AI Gemini (via ADC) to classify the sentiment of a client reply.
    Returns (sentiment_label, summary_text).
    """
    if not _is_vertex_configured() or not reply_text.strip():
        return Client.Sentiment.UNKNOWN, ""

    try:
        ai_client = _new_gemini_client()
        model_name = _gemini_lite_model_name()
        logger.info("[LLM] Calling %s for reply_sentiment_classification", model_name)

        prompt = (
            "You are analysing a reply email from a University Professor or Startup Founder in response to "
            "a personalized internship cold outreach email from a student candidate.\n\n"
            f"Organization/Company: {company_name}\n"
            f'Reply text:\n"""\n{reply_text[:3000]}\n"""\n\n'
            "Classify the sentiment into EXACTLY one of these categories:\n"
            "- Positive (warm, appreciative, open to discussion)\n"
            "- Interested (explicitly invites interview, phone call, CV review, or research task)\n"
            "- Neutral (acknowledgement or referral to another person/recruiting portal)\n"
            "- Negative (critical, unhappy, irritated)\n"
            "- Not Interested (polite decline, no current openings, asks to stop contacting)\n\n"
            "Output ONLY two lines:\n"
            "Line 1: The sentiment label (exactly one of: Positive, Interested, Neutral, Negative, Not Interested)\n"
            "Line 2: A one-sentence explanation of why you chose this sentiment.\n"
            "Nothing else."
        )

        response = _generate_content_with_retry(
            ai_client,
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0,
                max_output_tokens=120,
            ),
        )
        lines = response.text.strip().split("\n", 1)
        label = lines[0].strip()
        summary = lines[1].strip() if len(lines) > 1 else ""

        # Map to valid choice
        valid_map = {
            "Positive": Client.Sentiment.POSITIVE,
            "Interested": Client.Sentiment.INTERESTED,
            "Neutral": Client.Sentiment.NEUTRAL,
            "Negative": Client.Sentiment.NEGATIVE,
            "Not Interested": Client.Sentiment.NOT_INTERESTED,
        }
        sentiment = valid_map.get(label, Client.Sentiment.UNKNOWN)
        return sentiment, summary

    except Exception as exc:
        logger.warning("Sentiment analysis failed for %s: %s", company_name, exc)
        return Client.Sentiment.UNKNOWN, ""


def _find_all_mail_folder(mail):
    """
    List IMAP mailboxes and return the name of Gmail's 'All Mail' folder.
    Returns the folder name (bytes-decoded) or None if not found.
    """
    status, folders = mail.list()
    if status != "OK":
        return None
    for folder_line in folders:
        # Each line looks like: b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"'
        decoded = folder_line.decode("utf-8", errors="replace")
        if "\\All" in decoded:
            # Extract folder name from the quoted part at the end
            parts = decoded.rsplit('"', 2)
            if len(parts) >= 2:
                return parts[-2]
    return None


def _process_imap_message(msg, client, debug_log):
    """
    Process a single IMAP message: extract headers/body, build a stable
    message ID, and return a dict ready for EmailReply creation.
    Returns None if the message should be skipped (already stored / empty).
    """
    import hashlib

    message_id = msg.get("Message-ID", "").strip()
    if not message_id:
        raw_key = f"{client.pk}-" f"{msg.get('Date', '')}-" f"{msg.get('Subject', '')}"
        message_id = f"synthetic-{hashlib.sha256(raw_key.encode()).hexdigest()[:16]}"

    # Skip if already stored
    if EmailReply.objects.filter(message_id=message_id).exists():
        return None

    subject = _decode_mime_header(msg.get("Subject", ""))
    body = _extract_text_body(msg)

    # Skip empty bodies (auto-generated / bounce)
    if not body.strip():
        return None

    date_str = msg.get("Date", "")
    try:
        received_at = parsedate_to_datetime(date_str)
    except Exception:
        received_at = timezone.now()

    if timezone.is_naive(received_at):
        received_at = timezone.make_aware(received_at)

    in_reply_to = (msg.get("In-Reply-To", "") or "").strip()
    references = (msg.get("References", "") or "").strip()
    referenced_ids = re.findall(r"<[^>]+>", f"{in_reply_to} {references}")
    outbound = None
    if referenced_ids:
        outbound = (
            OutboundEmail.objects.filter(
                message_id__in=referenced_ids,
                status=OutboundEmail.DeliveryStatus.SENT,
                client=client,
            )
            .select_related("client")
            .order_by("-sent_at")
            .first()
        )
    if outbound and outbound.client_id:
        client = outbound.client

    if outbound is None:
        normalized_subject = re.sub(
            r"^(?:(?:re|fw|fwd)\s*:\s*)+", "", subject, flags=re.I
        ).strip().casefold()
        sent_subjects = [
            value.strip().casefold()
            for value in client.outbound_emails.filter(
                status=OutboundEmail.DeliveryStatus.SENT
            ).values_list("subject", flat=True)[:20]
            if value.strip()
        ]
        if not normalized_subject or normalized_subject not in sent_subjects:
            debug_log.append(
                f"  Skipped {message_id}: no matching outbound thread or subject"
            )
            return None

    # Ignore old/unrelated messages that pre-date our outbound contact.
    contact_time = outbound.sent_at if outbound else client.last_contacted_at
    if contact_time and received_at <= contact_time:
        debug_log.append(
            f"  Skipped {message_id}: received before outbound contact"
        )
        return None

    return {
        "message_id": message_id,
        "subject": subject,
        "body": body,
        "received_at": received_at,
        "client": client,
        "outbound_email": outbound,
    }


def scan_inbox_for_replies(triggered_by_user_id: int | None = None):
    """
    Connect to IMAP, scan for replies from pinged/follow-up clients,
    create EmailReply records, run sentiment analysis, and update client status.

    Uses two search strategies:
      1. FROM search — matches emails from the client's stored email address.
      2. SUBJECT search — matches "Re:" reply subjects containing the company
         name, catching replies from alternate email addresses.

    Searches Gmail's 'All Mail' folder (falls back to INBOX) so that
    archived / read replies are also found.  Only scans the last 90 days.

    Returns a summary dict with debug info.
    """
    from datetime import date

    from django.contrib.auth.models import User

    triggering_user = None
    if triggered_by_user_id:
        try:
            triggering_user = User.objects.get(pk=triggered_by_user_id)
        except User.DoesNotExist:
            pass

    sender_profile = _resolve_sender_profile(triggering_user)
    sender_error = _validate_sender_profile(sender_profile)
    imap_host = sender_profile["imap_host"]
    imap_port = sender_profile["imap_port"]
    username = sender_profile["mailbox_email"]
    password = sender_profile["mailbox_password"]

    if sender_error:
        return {"error": sender_error}

    # Clients we want to check for replies
    scannable = Client.objects.filter(
        status__in=_CONTACTED_STATUSES,
    ).exclude(email="")

    if not scannable.exists():
        return {
            "scanned": 0,
            "new_replies": 0,
            "message": "No pinged/follow-up clients to scan",
        }

    # Build lookups
    client_by_email = {c.email.lower().strip(): c for c in scannable}
    # For subject-based matching: map company names to clients
    client_by_company = {}
    for c in scannable:
        key = c.company_name.lower().strip()
        client_by_company.setdefault(key, []).append(c)

    new_replies = 0
    scanned = 0
    errors = []
    debug_log = []
    # Track message IDs we've already processed in this run to avoid duplicates
    processed_msg_ids = set()

    # SINCE date — only look at emails from the last 90 days
    since_date = (date.today() - timedelta(days=90)).strftime("%d-%b-%Y")

    try:
        timeout = _bounded_int_setting("IMAP_TIMEOUT_SECONDS", 30, 1, 120)
        imap_class = (
            imaplib.IMAP4_SSL
            if _bool_setting("IMAP_USE_SSL", True)
            else imaplib.IMAP4
        )
        mail = imap_class(imap_host, imap_port, timeout=timeout)
        mail.login(username, password)
        debug_log.append(f"Logged in as {username}")

        # Try to select [Gmail]/All Mail for comprehensive search
        mailbox = "INBOX"
        all_mail = _find_all_mail_folder(mail)
        if all_mail:
            status, _ = mail.select(f'"{all_mail}"', readonly=True)
            if status == "OK":
                mailbox = all_mail
                debug_log.append(f"Selected mailbox: {all_mail}")
            else:
                mail.select("INBOX", readonly=True)
                debug_log.append("All Mail unavailable, using INBOX")
        else:
            mail.select("INBOX", readonly=True)
            debug_log.append("All Mail folder not found, using INBOX")

        # ------------------------------------------------------------------
        # Strategy 1: Search by FROM (exact client email)
        # ------------------------------------------------------------------
        debug_log.append("--- Strategy 1: FROM search ---")
        for client_email, client in client_by_email.items():
            scanned += 1
            try:
                search_criteria = f'FROM "{client_email}" SINCE {since_date}'
                status, msg_nums = mail.search(None, search_criteria)

                if status != "OK" or not msg_nums[0]:
                    debug_log.append(
                        f"  {client.company_name} ({client_email}): 0 via FROM"
                    )
                    continue

                msg_id_list = msg_nums[0].split()
                debug_log.append(
                    f"  {client.company_name} ({client_email}): "
                    f"{len(msg_id_list)} via FROM"
                )

                for num in msg_id_list:
                    status, msg_data = mail.fetch(num, "(RFC822)")
                    if status != "OK" or not msg_data or not msg_data[0]:
                        continue

                    msg = email_lib.message_from_bytes(msg_data[0][1])
                    parsed = _process_imap_message(msg, client, debug_log)
                    if not parsed:
                        continue
                    if parsed["message_id"] in processed_msg_ids:
                        continue
                    processed_msg_ids.add(parsed["message_id"])

                    matched_client = parsed["client"]
                    sentiment, sentiment_summary = _analyze_reply_sentiment(
                        parsed["body"], matched_client.company_name
                    )
                    EmailReply.objects.create(
                        client=matched_client,
                        outbound_email=parsed["outbound_email"],
                        subject=parsed["subject"],
                        body=parsed["body"],
                        received_at=parsed["received_at"],
                        sentiment=sentiment,
                        sentiment_summary=sentiment_summary,
                        message_id=parsed["message_id"],
                    )
                    new_replies += 1
                    _update_client_reply(matched_client, parsed, sentiment)

            except Exception as exc:
                errors.append(f"FROM search — {client.company_name}: {exc}")
                logger.warning("IMAP FROM scan error for %s: %s", client_email, exc)

        # ------------------------------------------------------------------
        # Strategy 2: Search by SUBJECT for reply-pattern emails ("Re: ...")
        #   This catches replies sent from a different email address.
        # ------------------------------------------------------------------
        debug_log.append("--- Strategy 2: SUBJECT search ---")

        # Search for any email TO us with "Re:" in subject matching candidate outreach
        try:
            subject_criteria = (
                f'TO "{username}" SUBJECT "Re:" SINCE {since_date}'
            )
            status, msg_nums = mail.search(None, subject_criteria)

            candidate_count = 0
            if status == "OK" and msg_nums[0]:
                candidate_ids = msg_nums[0].split()
                candidate_count = len(candidate_ids)
                debug_log.append(
                    f"  Found {candidate_count} reply email(s) matching subject pattern"
                )

                for num in candidate_ids:
                    status, msg_data = mail.fetch(num, "(RFC822)")
                    if status != "OK" or not msg_data or not msg_data[0]:
                        continue

                    msg = email_lib.message_from_bytes(msg_data[0][1])
                    subject_raw = _decode_mime_header(msg.get("Subject", ""))

                    # Check sender — skip if it's from ourselves (our own outgoing)
                    from_header = msg.get("From", "").lower()
                    if username.lower() in from_header:
                        continue

                    # Try to match subject to a client by company name
                    subject_lower = subject_raw.lower()
                    matched_client = None
                    for company_key, company_clients in client_by_company.items():
                        if company_key in subject_lower and len(company_clients) == 1:
                            matched_client = company_clients[0]
                            break

                    if not matched_client:
                        continue

                    parsed = _process_imap_message(msg, matched_client, debug_log)
                    if not parsed:
                        continue
                    if parsed["message_id"] in processed_msg_ids:
                        continue
                    processed_msg_ids.add(parsed["message_id"])

                    debug_log.append(
                        f"  -> Matched reply to {matched_client.company_name} "
                        f"(from: {from_header.strip()})"
                    )

                    matched_client = parsed["client"]
                    sentiment, sentiment_summary = _analyze_reply_sentiment(
                        parsed["body"], matched_client.company_name
                    )
                    EmailReply.objects.create(
                        client=matched_client,
                        outbound_email=parsed["outbound_email"],
                        subject=parsed["subject"],
                        body=parsed["body"],
                        received_at=parsed["received_at"],
                        sentiment=sentiment,
                        sentiment_summary=sentiment_summary,
                        message_id=parsed["message_id"],
                    )
                    new_replies += 1
                    _update_client_reply(matched_client, parsed, sentiment)

            else:
                debug_log.append("  No subject-pattern replies found")

        except Exception as exc:
            errors.append(f"SUBJECT search: {exc}")
            logger.warning("IMAP SUBJECT scan error: %s", exc)

        mail.logout()

    except imaplib.IMAP4.error as exc:
        return {"error": f"IMAP connection failed: {exc}", "debug": debug_log}
    except Exception as exc:
        return {"error": f"IMAP error: {exc}", "debug": debug_log}

    return {
        "scanned": scanned,
        "new_replies": new_replies,
        "errors": errors,
        "mailbox": mailbox,
        "debug": debug_log,
    }


def _update_client_reply(client, parsed, sentiment):
    """Update a client record after a reply is found."""
    client.has_replied = True
    client.reply_snippet = parsed["body"][:300]
    client.last_reply_at = parsed["received_at"]
    client.replied_at = parsed["received_at"]
    client.sentiment = sentiment
    client.next_followup_due_at = None
    client.next_followup_at = None
    if client.status in _CONTACTED_STATUSES:
        client.status = Client.Status.REPLIED
    client.save(
        update_fields=[
            "has_replied",
            "reply_snippet",
            "last_reply_at",
            "replied_at",
            "sentiment",
            "status",
            "next_followup_due_at",
            "next_followup_at",
            "updated_at",
        ]
    )


# ---------------------------------------------------------------------------
# Follow-up email system
# ---------------------------------------------------------------------------

# Default intervals (days after last contact) for each follow-up round
_FOLLOWUP_INTERVALS = [3, 5, 9]
_MAX_FOLLOWUPS = 3

_CONTACTED_STATUSES = [
    Client.Status.PINGED,
    Client.Status.FOLLOW_UP,
    Client.Status.INITIAL_SENT,
    Client.Status.FOLLOWUP_READY,
    Client.Status.FOLLOWUP_SENT,
]


def _generate_followup_email(client, followup_number, sender_profile) -> tuple[str, str]:
    """
    Generate a follow-up email using Vertex AI Gemini (via ADC).
    """
    result = _generate_followup_result(client, followup_number, sender_profile)
    if not result.can_send:
        raise EmailGenerationError(result.error)
    return result.subject, result.body


def _static_followup_result(client, followup_number, sender_profile, error="", threaded_subject=None):
    from .prompt_registry import UNIFIED_TRACK, get_active_followup_prompt

    diagnostic = _sanitize_generation_error(error) if error else ""
    if not _bool_setting("ALLOW_STATIC_EMAIL_FALLBACK", False):
        return EmailGenerationResult("", "", "failed", diagnostic)

    if not threaded_subject:
        previous = client.outbound_emails.filter(
            status=OutboundEmail.DeliveryStatus.SENT
        ).order_by("-sent_at").first()
        raw_subject = (
            previous.subject
            if previous and previous.subject
            else client.draft_subject or format_dynamic_subject(
                "",
                company=client.company_name,
                industry=getattr(client, "industry_category", "") or client.industry,
            )
        )
        clean_subj = re.sub(r"^(?:re:\s*)+", "", raw_subject.strip(), flags=re.I).strip()
        threaded_subject = f"Re: {clean_subj}"

    prompt_data = get_active_followup_prompt(stage=followup_number, track=UNIFIED_TRACK)
    user_template = prompt_data["user_prompt"]
    context = _contact_template_context(client, sender_profile)
    brochure_url = context.get("brochure_drive_url") or context.get("cv_drive_url", "")
    rendered_body = (
        user_template.replace("{{contact_person}}", client.contact_person or "")
        .replace("{{recipient_name}}", context.get("recipient_name", "there"))
        .replace("{{first_name}}", context.get("first_name") or "there")
        .replace("{{company}}", client.company_name or "")
        .replace("{{industry_category}}", context.get("industry_category", "Other"))
        .replace("{{fest_edition}}", context.get("fest_edition", "Optima 2027"))
        .replace("{{sender_name}}", context.get("sender_name", "Optima Team"))
        .replace("{{sender_designation}}", context.get("sender_designation", "Core Team | Sponsorship & Marketing"))
        .replace("{{BROCHURE_DRIVE_URL}}", brochure_url)
        .replace("{{brochure_drive_url}}", brochure_url)
        .replace("{{CV_DRIVE_URL}}", brochure_url)
        .replace("{{cv_drive_url}}", brochure_url)
    )
    return EmailGenerationResult(
        threaded_subject,
        rendered_body,
        OutboundEmail.GenerationMode.STATIC_TEMPLATE,
        diagnostic,
    )


def _generate_followup_result(client, followup_number, sender_profile):
    from .prompt_registry import UNIFIED_TRACK, get_active_followup_prompt

    previous = client.outbound_emails.filter(
        status=OutboundEmail.DeliveryStatus.SENT
    ).order_by("-sent_at").first()

    raw_subject = ""
    if previous and previous.subject:
        raw_subject = previous.subject
    elif client.draft_subject:
        raw_subject = client.draft_subject
    else:
        raw_subject = format_dynamic_subject(
            "",
            company=client.company_name,
            industry=getattr(client, "industry_category", "") or client.industry,
        )

    clean_subject = re.sub(r"^(?:re:\s*)+", "", raw_subject.strip(), flags=re.I).strip()
    threaded_subject = f"Re: {clean_subject}"

    if not _is_vertex_configured():
        return _static_followup_result(
            client,
            followup_number,
            sender_profile,
            "Vertex AI is not configured (GOOGLE_CLOUD_PROJECT is missing).",
            threaded_subject=threaded_subject,
        )

    prompt_data = get_active_followup_prompt(stage=followup_number, track=UNIFIED_TRACK)
    system_prompt = prompt_data["system_prompt"]
    user_template = prompt_data["user_prompt"]

    context = _contact_template_context(client, sender_profile)
    brochure_url = context.get("brochure_drive_url") or context.get("cv_drive_url", "")
    replacements = {
        "{{contact_person}}": client.contact_person or "",
        "{{recipient_name}}": context.get("recipient_name", "there"),
        "{{first_name}}": context.get("first_name") or "there",
        "{{company}}": client.company_name or "",
        "{{industry_category}}": context.get("industry_category", "Other"),
        "{{fest_edition}}": context.get("fest_edition", "Optima 2027"),
        "{{sender_name}}": context.get("sender_name", "Optima Team"),
        "{{sender_designation}}": context.get("sender_designation", "Core Team | Sponsorship & Marketing"),
        "{{BROCHURE_DRIVE_URL}}": brochure_url,
        "{{brochure_drive_url}}": brochure_url,
        "{{CV_DRIVE_URL}}": brochure_url,
        "{{cv_drive_url}}": brochure_url,
    }
    rendered_system_prompt = system_prompt
    rendered_user_prompt = user_template
    for token, val in replacements.items():
        rendered_system_prompt = rendered_system_prompt.replace(token, str(val))
        rendered_user_prompt = rendered_user_prompt.replace(token, str(val))

    word_budget = {1: (45, 65), 2: (50, 70), 3: (40, 55)}.get(followup_number, (45, 70))
    contents_prompt = (
        f"{rendered_system_prompt}\n\n"
        f"RECIPIENT CONTEXT:\n"
        f"- Contact: {context.get('full_name') or context.get('recipient_name')}\n"
        f"- Company / Brand: {client.company_name}\n"
        f"- Industry Category: {context.get('industry_category', 'Other')}\n"
        f"- Previously Sent Email Subject: {clean_subject}\n"
        f"- Expected Thread Subject: {threaded_subject}\n\n"
        f"BROCHURE DELIVERY:\n"
        f"Do NOT attach any PDF or claim a file is attached. Link the brochure cleanly inline using [here]({brochure_url}).\n\n"
        f"TEMPLATE REFERENCE:\n{rendered_user_prompt}\n\n"
        f"TASK:\n"
        f"Generate Follow-up #{followup_number} maintaining exact email thread continuity with subject '{threaded_subject}'. "
        f"Word count MUST be between {word_budget[0]} and {word_budget[1]} words. "
        f"Return strictly JSON with 'subject' and 'body' string fields."
    )

    try:
        ai_client = _new_gemini_client()
        lite_model = _gemini_lite_model_name()
        logger.info("[LLM] Calling %s for followup_stage_%d", lite_model, followup_number)
        response = _generate_content_with_retry(
            ai_client,
            model=lite_model,
            contents=contents_prompt,
            config=types.GenerateContentConfig(
                temperature=0.25,
                max_output_tokens=600,
                response_mime_type="application/json",
                response_json_schema=_EMAIL_RESPONSE_SCHEMA,
                thinking_config=types.ThinkingConfig(thinking_budget=0),
            ),
        )
        resp_subject, resp_body = _parse_structured_email_response(response)
        clean_resp_subj = re.sub(r"^(?:re:\s*)+", "", (resp_subject or clean_subject).strip(), flags=re.I).strip()
        final_subject = f"Re: {clean_resp_subj or clean_subject}"
        final_body = _render_campaign_template(resp_body, context)

        from .generator import sanitize_humanized_copy
        final_body = sanitize_humanized_copy(
            final_body,
            sender_name=context.get("sender_name", "Optima Team"),
            strip_links=False,
        )

        return EmailGenerationResult(
            final_subject, final_body, OutboundEmail.GenerationMode.AI
        )
    except Exception as exc:
        logger.warning(
            "Follow-up generation failed for client %s: %s",
            client.pk,
            _sanitize_generation_error(exc),
        )
        return _static_followup_result(
            client, followup_number, sender_profile, exc, threaded_subject=threaded_subject
        )


def send_followups(
    triggered_by_user_id: int | None = None,
    run_id: int | None = None,
    client_ids: list[int] | None = None,
    force_due: bool = False,
):
    """Send due follow-ups with per-round idempotency and delivery provenance."""
    from django.contrib.auth.models import User

    triggering_user = User.objects.filter(pk=triggered_by_user_id).first()
    run = CampaignRun.objects.filter(pk=run_id).first() if run_id else None
    sender_profile = _resolve_sender_profile(triggering_user)
    sender_error = _validate_sender_profile(sender_profile)
    if sender_error:
        _save_run(
            run,
            status=CampaignRun.RunStatus.FAILED,
            current_step="mailbox setup",
            error_message=sender_error,
            finished_at=timezone.now(),
        )
        return {"sent": 0, "skipped": 0, "failed": 0, "details": [], "error": sender_error}

    # Mandatory Pre-Flight Inbox Sync before dispatching any follow-up email
    try:
        from outreach.services.inbound_tracker import sync_inbound_emails

        _save_run(run, current_step="syncing inbox")
        sync_inbound_emails(user_profile=sender_profile)
    except Exception as exc:
        logger.warning("Pre-flight inbox sync warning in send_followups: %s", exc)

    intervals = list(getattr(settings, "FOLLOWUP_INTERVALS_DAYS", _FOLLOWUP_INTERVALS))
    max_followups = int(getattr(settings, "MAX_FOLLOWUPS", _MAX_FOLLOWUPS))
    now = timezone.now()
    if client_ids:
        candidates = (
            Client.objects.filter(
                pk__in=client_ids,
                has_replied=False,
                replied_at__isnull=True,
                bounced_at__isnull=True,
                last_contacted_at__isnull=False,
                followup_count__lt=max_followups,
            )
            .exclude(email="")
            .exclude(
                Q(status__in=[Client.Status.REPLIED, Client.Status.BOUNCED, Client.Status.ARCHIVED, Client.Status.REJECTED, "Replied", "Bounced", "Archived", "Rejected", "Bounced / Undeliverable"])
                | Q(relevance_status=Client.RelevanceStatus.IRRELEVANT)
            )
            .order_by("pk")
        )
    else:
        candidates = (
            Client.objects.filter(
                status__in=_CONTACTED_STATUSES,
                has_replied=False,
                replied_at__isnull=True,
                bounced_at__isnull=True,
                last_contacted_at__isnull=False,
                followup_count__lt=max_followups,
            )
            .exclude(email="")
            .exclude(
                Q(status__in=[Client.Status.REPLIED, Client.Status.BOUNCED, Client.Status.ARCHIVED, Client.Status.REJECTED, "Replied", "Bounced", "Archived", "Rejected", "Bounced / Undeliverable"])
                | Q(relevance_status=Client.RelevanceStatus.IRRELEVANT)
            )
            .order_by("pk")
        )
    candidate_ids = list(candidates.values_list("pk", flat=True))
    _save_run(run, total=len(candidate_ids), processed=0, current_step="starting")
    cc_emails = [
        value.strip() for value in getattr(settings, "OUTREACH_CC_EMAILS", "").split(",")
        if value.strip()
    ]
    sent_count = skipped_count = failed_count = fallback_count = 0
    results = []

    try:
        for index, client_id in enumerate(candidate_ids, start=1):
            with transaction.atomic():
                client = Client.objects.select_for_update().get(pk=client_id)
                # Hard Pre-Flight Guard: Skip if replied, bounced, archived, irrelevant, or reached max follow-ups
                if (
                    client.has_replied
                    or client.replied_at is not None
                    or client.bounced_at is not None
                    or client.status in {Client.Status.REPLIED, Client.Status.BOUNCED, Client.Status.ARCHIVED, Client.Status.REJECTED, "Replied", "Bounced", "Archived", "Rejected", "Bounced / Undeliverable"}
                    or getattr(client, "relevance_status", None) == Client.RelevanceStatus.IRRELEVANT
                    or client.status not in set(_CONTACTED_STATUSES)
                    or client.followup_count >= max_followups
                    or not client.last_contacted_at
                ):
                    skipped_count += 1
                    _save_run(run, processed=index, sent=sent_count, failed=failed_count, log=results)
                    continue
                followup_num = client.followup_count + 1
                if not force_due and not client.is_followup_due:
                    skipped_count += 1
                    _save_run(run, processed=index, sent=sent_count, failed=failed_count, log=results)
                    continue
                idempotency_key = f"followup:{client.pk}:{followup_num}"
                prior_attempt = OutboundEmail.objects.select_for_update().filter(
                    idempotency_key=idempotency_key
                ).first()
                claimed = False
                if prior_attempt is None:
                    prior_attempt = OutboundEmail.objects.create(
                        client=client,
                        campaign_run=run,
                        team_member=triggering_user,
                        recipient=client.email,
                        subject="",
                        body="",
                        message_id=_make_outbound_message_id(sender_profile["mailbox_email"]),
                        generation_mode=OutboundEmail.GenerationMode.FAILED,
                        status=OutboundEmail.DeliveryStatus.PENDING,
                        followup_number=followup_num,
                        idempotency_key=idempotency_key,
                    )
                    claimed = True
                elif prior_attempt.status == OutboundEmail.DeliveryStatus.FAILED:
                    prior_attempt.status = OutboundEmail.DeliveryStatus.PENDING
                    prior_attempt.last_error = ""
                    prior_attempt.save(update_fields=["status", "last_error"])
                    claimed = True

                if not claimed:
                    if (
                        prior_attempt.status == OutboundEmail.DeliveryStatus.PENDING
                        and prior_attempt.attempt_count > 0
                    ):
                        prior_attempt.status = OutboundEmail.DeliveryStatus.UNKNOWN
                        prior_attempt.last_error = (
                            "A prior SMTP attempt did not record a final result; manual review is required."
                        )
                        prior_attempt.save(update_fields=["status", "last_error"])
                        failed_count += 1
                        results.append(
                            {"company": client.company_name, "status": "failed", "detail": prior_attempt.last_error}
                        )
                    else:
                        skipped_count += 1
                    _save_run(run, processed=index, sent=sent_count, failed=failed_count, log=results)
                    continue

            _save_run(run, current_company=client.company_name, current_step="generating")
            generation = _generate_followup_result(
                client, followup_num, sender_profile
            )
            if generation.mode != OutboundEmail.GenerationMode.AI:
                fallback_count += int(generation.can_send)
            previous = client.outbound_emails.filter(
                status=OutboundEmail.DeliveryStatus.SENT
            ).order_by("-sent_at").first()
            message_id = prior_attempt.message_id
            outbound, _ = OutboundEmail.objects.update_or_create(
                idempotency_key=idempotency_key,
                defaults={
                    "client": client,
                    "campaign_run": run,
                    "team_member": triggering_user,
                    "recipient": client.email,
                    "subject": generation.subject,
                    "body": generation.body,
                    "message_id": message_id,
                    "generation_mode": generation.mode if generation.can_send else OutboundEmail.GenerationMode.FAILED,
                    "generation_error": generation.error,
                    "status": OutboundEmail.DeliveryStatus.PENDING,
                    "followup_number": followup_num,
                    "last_error": "",
                },
            )
            if not generation.can_send:
                failed_count += 1
                outbound.status = OutboundEmail.DeliveryStatus.FAILED
                outbound.last_error = generation.error
                outbound.save(update_fields=["status", "last_error"])
                results.append({"company": client.company_name, "status": "failed", "detail": generation.error})
            else:
                _save_run(run, current_step="sending")
                outbound.attempt_count += 1
                outbound.save(update_fields=["attempt_count"])

                in_reply_to_val = ""
                if client.last_message_id:
                    in_reply_to_val = client.last_message_id
                elif previous and previous.message_id:
                    in_reply_to_val = previous.message_id
                if in_reply_to_val and not in_reply_to_val.strip().startswith("<"):
                    in_reply_to_val = f"<{in_reply_to_val.strip()}>"

                success, message = _send_single_email(
                    recipient_email=client.email,
                    subject=generation.subject,
                    body=generation.body,
                    cc_emails=cc_emails,
                    sender_profile=sender_profile,
                    message_id=message_id,
                    in_reply_to=in_reply_to_val,
                    references=in_reply_to_val,
                    stage=followup_num,
                    attach_cv=False,
                )
                if success:
                    sent_at = timezone.now()
                    with transaction.atomic():
                        locked = Client.objects.select_for_update().get(pk=client.pk)
                        # A reply discovered during generation/sending wins.
                        if not locked.has_replied:
                            locked.followup_count = followup_num
                            locked.followup_stage = followup_num
                            locked.last_contacted_at = sent_at
                            locked.last_message_id = message_id
                            if followup_num == 1:
                                locked.next_followup_due_at = sent_at + timedelta(days=5)
                                locked.next_followup_at = locked.next_followup_due_at
                                locked.status = Client.Status.FOLLOWUP_SENT
                            elif followup_num == 2:
                                locked.next_followup_due_at = sent_at + timedelta(days=9)
                                locked.next_followup_at = locked.next_followup_due_at
                                locked.status = Client.Status.FOLLOWUP_SENT
                            else:
                                locked.followup_stage = Client.FollowupStage.COMPLETED
                                locked.next_followup_due_at = None
                                locked.next_followup_at = None
                                locked.status = Client.Status.ARCHIVED
                            locked.save(
                                update_fields=[
                                    "followup_count",
                                    "followup_stage",
                                    "last_contacted_at",
                                    "last_message_id",
                                    "next_followup_due_at",
                                    "next_followup_at",
                                    "status",
                                    "updated_at",
                                ]
                            )
                    outbound.status = OutboundEmail.DeliveryStatus.SENT
                    outbound.sent_at = sent_at
                    outbound.save(update_fields=["status", "sent_at"])
                    ActionLog.objects.create(
                        team_member=triggering_user,
                        client=client,
                        outbound_email=outbound,
                        notes=f"Follow-up #{followup_num} ({generation.mode}). Subject: {generation.subject}",
                    )
                    sent_count += 1
                    results.append({"company": client.company_name, "status": "sent", "followup": followup_num, "generation_mode": generation.mode})
                else:
                    failed_count += 1
                    outbound.status = OutboundEmail.DeliveryStatus.FAILED
                    outbound.last_error = _sanitize_generation_error(message)
                    outbound.save(update_fields=["status", "last_error"])
                    results.append({"company": client.company_name, "status": "failed", "detail": message})

            _save_run(run, processed=index, sent=sent_count, failed=failed_count, fallback_count=fallback_count, log=results)

            batch_delay = getattr(settings, "OUTREACH_BATCH_DELAY_SECONDS", 2.5)
            if index < len(candidate_ids) and batch_delay > 0:
                time.sleep(batch_delay)

        _save_run(run, status=CampaignRun.RunStatus.COMPLETED, current_step="done", current_company="", finished_at=timezone.now())
        return {"sent": sent_count, "skipped": skipped_count, "failed": failed_count, "fallback_count": fallback_count, "details": results}
    except Exception as exc:
        diagnostic = _sanitize_generation_error(exc)
        logger.exception("Follow-up run %s failed", run.pk if run else "untracked")
        _save_run(run, status=CampaignRun.RunStatus.FAILED, current_step="failed", error_message=diagnostic, finished_at=timezone.now())
        return {"sent": sent_count, "skipped": skipped_count, "failed": failed_count, "details": results, "error": diagnostic}


@shared_task(name="outreach.send_followups")
def send_followups_task(triggered_by_user_id=None, run_id=None, client_ids=None, force_due=False):
    return send_followups(
        triggered_by_user_id=triggered_by_user_id,
        run_id=run_id,
        client_ids=client_ids,
        force_due=force_due,
    )


@shared_task(name="outreach.scan_inbox_for_replies")
def scan_inbox_for_replies_task(triggered_by_user_id=None, run_id=None):
    run = CampaignRun.objects.filter(pk=run_id).first() if run_id else None
    _save_run(run, current_step="scanning")
    try:
        result = scan_inbox_for_replies(triggered_by_user_id=triggered_by_user_id)
        if result.get("error"):
            _save_run(run, status=CampaignRun.RunStatus.FAILED, current_step="failed", error_message=result["error"], log=result.get("debug", []), finished_at=timezone.now())
        else:
            _save_run(run, status=CampaignRun.RunStatus.COMPLETED, current_step="done", total=result.get("scanned", 0), processed=result.get("scanned", 0), sent=result.get("new_replies", 0), log=result.get("debug", []), finished_at=timezone.now())
        return result
    except Exception as exc:
        diagnostic = _sanitize_generation_error(exc)
        _save_run(run, status=CampaignRun.RunStatus.FAILED, current_step="failed", error_message=diagnostic, finished_at=timezone.now())
        raise
