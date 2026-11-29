"""
Inbound Email Tracking and Automated Bounce & Reply Detection Service.
Supports both IMAP (default) and Gmail API protocols.
Detects:
1. Delivery failure notices / bounces (550 User unknown, Address not found, MAILER-DAEMON)
2. Genuine replies from contacted targets with threading and sentiment classification
"""
from __future__ import annotations

from datetime import datetime, timedelta
import email as email_lib
from email.header import decode_header
from email.utils import parsedate_to_datetime
import imaplib
import json
import logging
import re
import threading
import time
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from outreach.models import ActionLog, Client, EmailReply, OutboundEmail, Target

logger = logging.getLogger(__name__)

# Bounced and undeliverable sender markers
BOUNCE_SENDER_PATTERNS = (
    re.compile(r"mailer-daemon", re.I),
    re.compile(r"postmaster", re.I),
    re.compile(r"qmail-send", re.I),
    re.compile(r"mailrly", re.I),
    re.compile(r"delivery-subsystem", re.I),
    re.compile(r"daemon@", re.I),
    re.compile(r"noreply.*googlemail\.com", re.I),
)

# Common bounce and delivery failure subject phrases
BOUNCE_SUBJECT_PATTERNS = (
    re.compile(r"delivery\s+status", re.I),
    re.compile(r"undeliverable", re.I),
    re.compile(r"mail\s+delivery\s+failed", re.I),
    re.compile(r"failure\s+notice", re.I),
    re.compile(r"returned\s+mail", re.I),
    re.compile(r"address\s+not\s+found", re.I),
    re.compile(r"undelivered\s+mail", re.I),
    re.compile(r"permanent\s+error", re.I),
)

# Bounce body failure keywords
BOUNCE_BODY_KEYWORDS = (
    "address not found",
    "550 5.1.1",
    "the email account that you tried to reach does not exist",
    "recipient address rejected: user unknown",
    "recipient address rejected",
    "user unknown in local recipient table",
    "user unknown",
    "delivery status notification (failure)",
    "mail delivery failed",
    "could not be delivered",
    "no such user",
    "550 user unknown",
    "mailbox unavailable",
    "permanent error",
)

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")

_AUTO_SYNC_LOCK = threading.Lock()
_LAST_AUTO_SYNC_TS: float = 0.0
_MULTI_PART_TLDS = {
    "ac.in", "edu.in", "res.in", "gov.in", "co.in",
    "ac.uk", "co.uk", "org.uk",
    "edu.au", "com.au",
    "ac.jp", "co.jp",
}


def _extract_root_domain(email_addr: str) -> str:
    """Extract institutional/registrable root domain (e.g. math.iitb.ac.in -> iitb.ac.in)."""
    if "@" not in (email_addr or ""):
        return ""
    domain = email_addr.strip().lower().split("@")[-1]
    parts = [p for p in domain.split(".") if p]
    if len(parts) <= 2:
        return domain
    if ".".join(parts[-2:]) in _MULTI_PART_TLDS and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _strip_reply_prefixes(subject: str) -> str:
    """Strip leading Re:/Fwd: prefixes and normalize whitespace/case."""
    cleaned = (subject or "").strip()
    while True:
        updated = re.sub(r"^(?:re|fwd|fw)\s*:\s*", "", cleaned, flags=re.I).strip()
        if updated == cleaned:
            break
        cleaned = updated
    return re.sub(r"\s+", " ", cleaned).lower()


def build_imap_search_criteria(lookback_days: int | None = 7) -> str:
    """
    Convert `lookback_days` into an IMAP-compliant `SINCE "DD-Mon-YYYY"` search string.
    Returns `"ALL"` when `lookback_days` is None or <= 0 ("All time").
    """
    if lookback_days is not None and int(lookback_days) > 0:
        cutoff_date = timezone.localdate() - timedelta(days=int(lookback_days))
        # IMAP requires English month abbreviations (DD-Mon-YYYY)
        imap_date_str = cutoff_date.strftime("%d-%b-%Y")
        return f'(SINCE "{imap_date_str}")'
    return "ALL"


def sync_inbound_emails_with_cooldown(
    cooldown_seconds: int = 60,
    user_profile: dict[str, Any] | None = None,
    lookback_days: int | None = 7,
) -> dict[str, Any]:
    """
    Run sync_inbound_emails() at most once per `cooldown_seconds` window.
    Prevents rapid page refreshes from opening redundant IMAP connections while
    keeping follow-up queue views fresh.
    """
    global _LAST_AUTO_SYNC_TS
    now_mono = time.monotonic()
    with _AUTO_SYNC_LOCK:
        if cooldown_seconds > 0 and _LAST_AUTO_SYNC_TS > 0 and (now_mono - _LAST_AUTO_SYNC_TS) < cooldown_seconds:
            return {
                "status": "skipped_cooldown",
                "checked": 0,
                "replies": 0,
                "bounces": 0,
                "replies_detected": 0,
                "bounces_detected": 0,
            }
        _LAST_AUTO_SYNC_TS = now_mono

    return sync_inbound_emails(user_profile=user_profile, lookback_days=lookback_days)


def clean_email_str(raw_str: str | None) -> str:
    """Normalize raw string or header to a lowercase trimmed email address."""
    if not raw_str:
        return ""
    match = re.search(r"[\w\.\+-]+@[\w\.-]+", raw_str)
    return match.group(0).lower() if match else raw_str.strip().lower()


def _get_self_emails(user_email: str = "") -> set[str]:
    """Build set of all user/sender email addresses to strictly ignore as inbound replies."""
    self_emails = {
        clean_email_str(user_email),
        clean_email_str(getattr(settings, "EMAIL_HOST_USER", "")),
        clean_email_str(getattr(settings, "DEFAULT_FROM_EMAIL", "")),
        clean_email_str(getattr(settings, "IMAP_EMAIL", "")),
    }
    try:
        from outreach.models import CandidateProfile, Profile

        active_profile = Profile.get_active_profile()
        if active_profile and getattr(active_profile, "email", ""):
            self_emails.add(clean_email_str(active_profile.email))
        for cp_email in CandidateProfile.objects.values_list("email", flat=True):
            if cp_email:
                self_emails.add(clean_email_str(cp_email))
    except Exception:
        pass
    self_emails.discard("")
    self_emails.discard("webmaster@localhost")
    return self_emails


def decode_mime_header(raw: str | None) -> str:
    """Decode an RFC 2047 MIME-encoded header string."""
    if not raw:
        return ""
    parts = decode_header(raw)
    decoded = []
    for data, charset in parts:
        if isinstance(data, bytes):
            decoded.append(data.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(str(data))
    return "".join(decoded).strip()


def extract_text_body(msg: email_lib.message.Message) -> str:
    """Extract plain text or HTML body from a Python email.message object."""
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            if ct == "text/plain" and part.get("Content-Disposition") != "attachment":
                payload = part.get_payload(decode=True)
                charset = part.get_content_charset() or "utf-8"
                if payload:
                    return payload.decode(charset, errors="replace")
        for part in msg.walk():
            ct = part.get_content_type()
            if ct == "text/html" and part.get("Content-Disposition") != "attachment":
                payload = part.get_payload(decode=True)
                charset = part.get_content_charset() or "utf-8"
                if payload:
                    return payload.decode(charset, errors="replace")
    else:
        payload = msg.get_payload(decode=True)
        charset = msg.get_content_charset() or "utf-8"
        if payload:
            return payload.decode(charset, errors="replace")
    return ""


def is_bounce_email(sender: str, subject: str, body: str) -> bool:
    """Determine whether an inbound email represents a delivery failure or bounce."""
    clean_sender = (sender or "").strip().lower()
    clean_subj = (subject or "").strip().lower()
    clean_body = (body or "").strip().lower()

    for pat in BOUNCE_SENDER_PATTERNS:
        if pat.search(clean_sender):
            return True

    for pat in BOUNCE_SUBJECT_PATTERNS:
        if pat.search(clean_subj):
            return True

    for kw in BOUNCE_BODY_KEYWORDS:
        if kw in clean_body:
            return True

    return False


def extract_bounced_addresses(raw_body: str, active_target_emails: set[str]) -> list[str]:
    """
    Extract failed recipient email addresses from qmail-send, Postfix, and RFC 3464
    bounce payloads, matched against known target emails.
    """
    found: set[str] = set()
    body_lower = (raw_body or "").lower()
    normalized_targets = {e.strip().lower() for e in active_target_emails if e}

    # 1. Check for qmail-style "<user@domain.ac.in>:" error headers
    qmail_matches = re.findall(r"<([\w\.\+-]+@[\w\.-]+\.\w+)>:", body_lower)
    for addr in qmail_matches:
        if addr in normalized_targets:
            found.add(addr)

    # 2. Check for RFC 3464 Final-Recipient / Original-Recipient lines
    rfc_matches = re.findall(
        r"(?:final-recipient|original-recipient):\s*rfc822;\s*([\w\.\+-]+@[\w\.-]+\.\w+)",
        body_lower,
    )
    for addr in rfc_matches:
        if addr in normalized_targets:
            found.add(addr)

    # 3. Fallback: If body contains permanent 550 bounce indicators, match known active targets
    bounce_indicators = (
        "550 5.1.1",
        "user unknown",
        "does not exist",
        "recipient address rejected",
        "no such user",
        "permanent error",
    )
    if any(ind in body_lower for ind in bounce_indicators):
        for target_email in normalized_targets:
            if target_email in body_lower:
                found.add(target_email)

    return list(found)


def extract_bounce_details(
    msg: email_lib.message.Message,
    body: str,
    user_email: str = "",
) -> tuple[str | None, str]:
    """
    Extracts the destination email address and error explanation from a bounce report.
    Returns (target_email, bounce_reason).
    """
    candidates: list[str] = []
    part_bodies: list[str] = [body or ""]

    # 1. Check RFC 3464 DSN report headers & collect text/plain, delivery-status, rfc822-headers parts
    dsn_headers = [
        msg.get("Final-Recipient", ""),
        msg.get("Original-Recipient", ""),
        msg.get("X-Failed-Recipients", ""),
    ]
    if msg.is_multipart():
        for part in msg.walk():
            for hdr in ("Final-Recipient", "Original-Recipient", "X-Failed-Recipients"):
                val = part.get(hdr)
                if val:
                    dsn_headers.append(val)
            ct = part.get_content_type()
            if ct in ("text/plain", "message/delivery-status", "text/rfc822-headers"):
                try:
                    payload = part.get_payload(decode=True)
                    if payload:
                        part_bodies.append(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
                    elif isinstance(part.get_payload(), str):
                        part_bodies.append(part.get_payload())
                except Exception:
                    pass

    combined_body = "\n".join(part_bodies)

    for hdr in dsn_headers:
        if hdr:
            matches = EMAIL_REGEX.findall(hdr)
            candidates.extend(matches)

    # 2. Prioritize qmail-send "<user@domain>:" and RFC 3464 body lines before generic regex
    qmail_matches = re.findall(r"<([\w\.\+-]+@[\w\.-]+\.\w+)>:", combined_body)
    candidates.extend(qmail_matches)
    rfc_body_matches = re.findall(
        r"(?:final-recipient|original-recipient):\s*rfc822;\s*([\w\.\+-]+@[\w\.-]+\.\w+)",
        combined_body,
        flags=re.I,
    )
    candidates.extend(rfc_body_matches)

    # 3. Extract potential email addresses mentioned in combined body
    body_matches = EMAIL_REGEX.findall(combined_body)
    candidates.extend(body_matches)

    # Exclude system/user addresses
    filtered_candidates = []
    ignored_domains = {"googlemail.com", "gmail.com", "google.com", "daemon", "postmaster"}
    user_clean = user_email.lower().strip() if user_email else ""

    for c in candidates:
        c_clean = c.strip().lower()
        if user_clean and c_clean == user_clean:
            continue
        domain = c_clean.split("@")[-1] if "@" in c_clean else ""
        if domain in ignored_domains and ("mailer-daemon" in c_clean or "postmaster" in c_clean or "noreply" in c_clean):
            continue
        filtered_candidates.append(c_clean)

    # Check which candidate exists in our Client database
    matched_target = None
    matched_email = None
    for cand in filtered_candidates:
        client = Client.objects.filter(email__iexact=cand).first()
        if client:
            matched_target = client
            matched_email = client.email
            break

    # Determine bounce reason explanation
    lower_body = body.lower()
    if "550 5.1.1" in lower_body or "the email account that you tried to reach does not exist" in lower_body:
        reason = "Recipient address does not exist / 550 User unknown"
    elif "recipient address rejected: user unknown" in lower_body or "user unknown" in lower_body:
        reason = "Recipient address rejected: User unknown"
    elif "address not found" in lower_body:
        reason = "Address not found / 550 User unknown"
    elif "mailbox unavailable" in lower_body:
        reason = "Mailbox unavailable / 550 Recipient rejected"
    elif "quota exceeded" in lower_body or "mailbox is full" in lower_body:
        reason = "Mailbox full / Quota exceeded"
    else:
        reason = "550 Address Not Found / Delivery Failure"

    return matched_email, reason


def sync_inbound_emails(
    user_profile: dict[str, Any] | None = None,
    lookback_days: int | None = 7,
) -> dict[str, Any]:
    """
    Connects to Gmail via IMAP, selects '[Gmail]/All Mail' (with 'INBOX' fallback),
    applies the configurable lookback_days SINCE filter, parses bounces and genuine
    external replies, and updates Target statuses directly.
    """
    search_criteria = build_imap_search_criteria(lookback_days)
    results: dict[str, Any] = {
        "checked": 0,
        "replies": 0,
        "bounces": 0,
        "lookback_days": lookback_days,
        "imap_search": search_criteria,
        "errors": [],
        "details": [],
    }

    user = (
        (user_profile.get("mailbox_email") if user_profile else "")
        or getattr(settings, "EMAIL_HOST_USER", "")
        or getattr(settings, "IMAP_EMAIL", "")
    )
    password = (
        (user_profile.get("mailbox_password") if user_profile else "")
        or getattr(settings, "EMAIL_HOST_PASSWORD", "")
        or getattr(settings, "IMAP_PASSWORD", "")
    )
    host = (
        (user_profile.get("imap_host") if user_profile else "")
        or getattr(settings, "IMAP_HOST", "imap.gmail.com")
    )
    port = int(
        (user_profile.get("imap_port") if user_profile else 0)
        or getattr(settings, "IMAP_PORT", 993)
    )

    if not user or not password:
        try:
            from outreach.tasks import _resolve_sender_profile
            sp = _resolve_sender_profile()
            user = user or sp.get("mailbox_email", "")
            password = password or sp.get("mailbox_password", "")
            host = host or sp.get("imap_host", "imap.gmail.com")
            port = port or int(sp.get("imap_port", 993))
        except Exception:
            pass

    if not user or not password:
        err = "IMAP Login Failed: Mailbox email or app password is not configured."
        results["errors"].append(err)
        results["status"] = "error"
        results["replies_detected"] = 0
        results["bounces_detected"] = 0
        return results

    try:
        timeout = int(getattr(settings, "IMAP_TIMEOUT_SECONDS", 30))
        mail = imaplib.IMAP4_SSL(host, port, timeout=timeout)
        mail.login(user, password)
    except Exception as e:
        results["errors"].append(f"IMAP Login Failed: {str(e)}")
        results["status"] = "error"
        results["replies_detected"] = 0
        results["bounces_detected"] = 0
        return results

    # Explicitly select '[Gmail]/All Mail' (readonly) so both Inbox and Archived threads are scanned
    status, _ = mail.select('"[Gmail]/All Mail"', readonly=True)
    if status != "OK":
        status, _ = mail.select("[Gmail]/All Mail", readonly=True)
    if status != "OK":
        status, _ = mail.select("INBOX", readonly=True)

    status, data = mail.search(None, search_criteria)

    # If All Mail returned nothing, also check INBOX
    if status != "OK" or not data or not data[0]:
        mail.select("INBOX", readonly=True)
        status, data = mail.search(None, search_criteria)

    if status != "OK" or not data or not data[0]:
        try:
            mail.logout()
        except Exception:
            pass
        results["status"] = "success"
        results["replies_detected"] = 0
        results["bounces_detected"] = 0
        return results

    msg_nums = data[0].split()
    results["checked"] = len(msg_nums)

    # Cache active targets for O(1) matching
    active_targets = {
        t.email.strip().lower(): t
        for t in Target.objects.filter(
            status__in=[
                "SENT",
                "FOLLOWUP_SENT",
                Client.Status.INITIAL_SENT,
                Client.Status.FOLLOWUP_SENT,
                Client.Status.PINGED,
                Client.Status.SENDING,
                Client.Status.FOLLOWUP_READY,
                Client.Status.FOLLOW_UP,
            ]
        )
    }

    message_id_map: dict[str, Client] = {}
    for t in Target.objects.exclude(last_message_id="").exclude(last_message_id__isnull=True):
        if t.last_message_id:
            raw_mid = t.last_message_id.strip()
            message_id_map[raw_mid] = t
            stripped_mid = raw_mid.strip("<>")
            if stripped_mid:
                message_id_map[stripped_mid] = t

    sent_outbounds = (
        OutboundEmail.objects.filter(status=OutboundEmail.DeliveryStatus.SENT)
        .exclude(message_id="")
        .select_related("client")
    )
    outbound_subjects_by_client: dict[int, set[str]] = {}
    for ob in sent_outbounds:
        if ob.client_id and ob.message_id:
            raw_mid = ob.message_id.strip()
            message_id_map[raw_mid] = ob.client
            stripped_mid = raw_mid.strip("<>")
            if stripped_mid:
                message_id_map[stripped_mid] = ob.client
        if ob.client_id and ob.subject:
            norm_subj = _strip_reply_prefixes(ob.subject)
            if norm_subj:
                outbound_subjects_by_client.setdefault(ob.client_id, set()).add(norm_subj)

    all_targets = {t.email.strip().lower(): t for t in Target.objects.all()}
    self_emails = _get_self_emails(user)

    for num in reversed(msg_nums[-150:]):  # Scan recent 150 emails for efficiency
        try:
            _, msg_data = mail.fetch(num, "(RFC822)")
            if not msg_data or not msg_data[0]:
                continue
            msg = email_lib.message_from_bytes(msg_data[0][1])

            from_header = clean_email_str(decode_mime_header(msg.get("From", "")))
            subject_header = decode_mime_header(msg.get("Subject", ""))
            in_reply_to = (msg.get("In-Reply-To") or "").strip()
            references = (msg.get("References") or "").strip()
            msg_id_header = (msg.get("Message-ID") or "").strip()

            # CRITICAL GUARD: Never treat our own sent emails or follow-ups as inbound replies!
            if (
                from_header in self_emails
                or (msg_id_header and (msg_id_header in message_id_map or msg_id_header.strip("<>") in message_id_map))
            ):
                continue

            # -------------------------------------------------------------
            # A. BOUNCE / DELIVERY FAILURE DETECTION
            # -------------------------------------------------------------
            is_bounce_sender = any(
                b in from_header
                for b in ["mailer-daemon", "postmaster", "googlemail", "daemon@", "qmail-send", "mailrly"]
            )
            is_bounce_subject = any(
                s in subject_header.lower()
                for s in [
                    "failure",
                    "undelivered",
                    "delivery status",
                    "returned mail",
                    "undeliverable",
                    "permanent error",
                ]
            )

            if is_bounce_sender or is_bounce_subject:
                # Extract failed recipient email from body or headers
                failed_email = None

                # Check header first
                if msg.get("X-Failed-Recipients"):
                    failed_email = clean_email_str(msg.get("X-Failed-Recipients"))

                # Search raw payload for target emails (text/plain, delivery-status, rfc822-headers)
                body_content = ""
                for part in msg.walk():
                    content_type = part.get_content_type()
                    if content_type in ["text/plain", "message/delivery-status", "text/rfc822-headers"]:
                        try:
                            payload_bytes = part.get_payload(decode=True)
                            if payload_bytes:
                                body_content += payload_bytes.decode("utf-8", errors="ignore") + " "
                            else:
                                body_content += str(part.get_payload()) + " "
                        except Exception:
                            pass
                if not body_content.strip():
                    body_content = extract_text_body(msg)

                # Match qmail-send / RFC 3464 / 550 bounce formats against known targets
                if not failed_email:
                    active_set = set(active_targets.keys())
                    extracted = extract_bounced_addresses(body_content, active_set)
                    if extracted:
                        failed_email = extracted[0]

                # Also search all non-bounced targets in database
                if not failed_email:
                    non_bounced_set = {
                        e for e, tgt in all_targets.items() if tgt.status != Client.Status.BOUNCED
                    }
                    extracted_all = extract_bounced_addresses(body_content, non_bounced_set)
                    if extracted_all:
                        failed_email = extracted_all[0]

                target = active_targets.get(failed_email) or all_targets.get(failed_email)
                if target and target.status != Client.Status.BOUNCED:
                    target.status = Client.Status.BOUNCED
                    target.bounced_at = timezone.now()
                    # De-register pending follow-ups
                    target.next_followup_due_at = None
                    target.next_followup_at = None
                    lower_body_content = body_content.lower()
                    if "550 5.1.1" in lower_body_content or "does not exist" in lower_body_content:
                        target.bounce_reason = "550 5.1.1 User unknown / Permanent delivery failure"
                    elif "address not found" in lower_body_content:
                        target.bounce_reason = "Address not found / 550 User unknown"
                    elif "rejected" in lower_body_content:
                        target.bounce_reason = "Recipient address rejected"
                    else:
                        target.bounce_reason = "550 Address Not Found / Delivery Failure"

                    target.save(
                        update_fields=[
                            "status",
                            "bounced_at",
                            "bounce_reason",
                            "next_followup_due_at",
                            "next_followup_at",
                            "updated_at",
                        ]
                    )
                    results["bounces"] += 1
                    results["details"].append({
                        "type": "bounce",
                        "target_id": target.pk,
                        "email": target.email,
                        "name": target.contact_person,
                        "reason": target.bounce_reason,
                    })
                    try:
                        ActionLog.objects.create(
                            client=target,
                            notes=f"Flagged as Bounced: {target.bounce_reason}",
                        )
                    except Exception:
                        pass
                    if failed_email in active_targets:
                        del active_targets[failed_email]
                    continue

            # -------------------------------------------------------------
            # B. GENUINE INBOUND REPLY DETECTION
            # -------------------------------------------------------------
            matched_target = None

            # Layer 1: Check Message-ID in In-Reply-To or References
            for ref in [in_reply_to, references]:
                if not ref:
                    continue
                for known_mid, t in message_id_map.items():
                    if known_mid in ref:
                        matched_target = t
                        break
                if matched_target:
                    break

            # Layer 2: Fallback to From: address matching
            user_clean = clean_email_str(user)
            settings_user_clean = clean_email_str(getattr(settings, "EMAIL_HOST_USER", ""))
            is_self_sender = from_header in {user_clean, settings_user_clean}
            if not matched_target and not is_self_sender and from_header in active_targets:
                matched_target = active_targets[from_header]
            elif not matched_target and not is_self_sender and from_header in all_targets:
                tgt = all_targets[from_header]
                if tgt.status != Client.Status.REPLIED:
                    matched_target = tgt

            # Layer 3: Subject + Institutional Root Domain Fallback (e.g. alias keshari@iitb.ac.in vs keshari@math.iitb.ac.in)
            if (
                not matched_target
                and not is_self_sender
                and subject_header.strip().lower().startswith("re:")
            ):
                incoming_root = _extract_root_domain(from_header)
                clean_incoming_subj = _strip_reply_prefixes(subject_header)
                if incoming_root and clean_incoming_subj:
                    for tgt in active_targets.values():
                        if _extract_root_domain(tgt.email) != incoming_root:
                            continue
                        candidate_subjs = set(outbound_subjects_by_client.get(tgt.pk, set()))
                        if tgt.draft_subject:
                            norm_draft = _strip_reply_prefixes(tgt.draft_subject)
                            if norm_draft:
                                candidate_subjs.add(norm_draft)
                        if any(s in clean_incoming_subj or clean_incoming_subj in s for s in candidate_subjs):
                            matched_target = tgt
                            break

            if matched_target and matched_target.status != Client.Status.REPLIED:
                matched_target.status = Client.Status.REPLIED
                if not matched_target.replied_at:
                    matched_target.replied_at = timezone.now()
                matched_target.has_replied = True
                # De-register pending follow-ups
                matched_target.next_followup_due_at = None
                matched_target.next_followup_at = None
                body_text = extract_text_body(msg)
                if body_text:
                    matched_target.reply_snippet = body_text[:300].strip()
                    matched_target.last_reply_at = matched_target.replied_at
                    matched_target.save(
                        update_fields=[
                            "status",
                            "replied_at",
                            "has_replied",
                            "reply_snippet",
                            "last_reply_at",
                            "next_followup_due_at",
                            "next_followup_at",
                            "updated_at",
                        ]
                    )
                else:
                    matched_target.save(
                        update_fields=[
                            "status",
                            "replied_at",
                            "has_replied",
                            "next_followup_due_at",
                            "next_followup_at",
                            "updated_at",
                        ]
                    )

                results["replies"] += 1
                results["details"].append({
                    "type": "reply",
                    "target_id": matched_target.pk,
                    "email": matched_target.email,
                    "name": matched_target.contact_person,
                    "snippet": body_text[:100] if body_text else "",
                })

                if msg_id_header and not EmailReply.objects.filter(message_id=msg_id_header).exists():
                    try:
                        if matched_target.sentiment and matched_target.sentiment != "Unknown":
                            sentiment = matched_target.sentiment
                            summary = "Already classified"
                        else:
                            from outreach.tasks import _analyze_reply_sentiment

                            sentiment, summary = _analyze_reply_sentiment(
                                body_text or subject_header, matched_target.company_name
                            )
                            matched_target.sentiment = sentiment
                            matched_target.save(update_fields=["sentiment", "updated_at"])
                        EmailReply.objects.get_or_create(
                            client=matched_target,
                            message_id=msg_id_header,
                            defaults={
                                "subject": subject_header,
                                "body": body_text,
                                "received_at": matched_target.replied_at,
                                "sentiment": sentiment,
                                "sentiment_summary": summary,
                            },
                        )
                    except Exception:
                        pass

                try:
                    ActionLog.objects.create(
                        client=matched_target,
                        notes=f"Inbound reply received from {matched_target.email}",
                    )
                except Exception:
                    pass

                if matched_target.email.lower() in active_targets:
                    del active_targets[matched_target.email.lower()]

        except Exception:
            continue

    try:
        mail.logout()
    except Exception:
        pass

    results["status"] = "success" if not results["errors"] else "partial"
    results["replies_detected"] = results["replies"]
    results["bounces_detected"] = results["bounces"]
    return results


class InboundEmailTracker:
    """
    Unified Inbound Email Tracker supporting IMAP and Gmail API.
    Detects replies and bounces, updating database status and stopping follow-ups.
    """

    def __init__(self, method: str | None = None):
        self.method = (
            method
            or getattr(settings, "INBOUND_TRACKING_METHOD", "imap")
            or "imap"
        ).lower().strip()

    def sync(self, user_profile: dict[str, Any] | None = None) -> dict[str, Any]:
        """
        Executes inbox synchronization for bounces and replies.
        Returns summary statistics dictionary.
        """
        if self.method == "gmail_api":
            return self._sync_gmail_api(user_profile)
        return sync_inbound_emails(user_profile)

    def _sync_gmail_api(self, user_profile: dict[str, Any] | None = None) -> dict[str, Any]:
        """Scans mailbox via Google Gmail REST API with readonly scope."""
        from pathlib import Path
        try:
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build
        except ImportError:
            return {
                "status": "error",
                "error": "google-api-python-client is not installed.",
                "replies_detected": 0,
                "bounces_detected": 0,
            }

        token_path = getattr(settings, "GMAIL_TOKEN_PATH", None) or (settings.BASE_DIR / "token.json")
        token_path = Path(token_path)
        if not token_path.exists():
            return {
                "status": "error",
                "error": "Gmail API token.json not found.",
                "replies_detected": 0,
                "bounces_detected": 0,
            }

        replies_count = 0
        bounces_count = 0
        details: list[dict[str, Any]] = []

        try:
            creds = Credentials.from_authorized_user_file(str(token_path))
            service = build("gmail", "v1", credentials=creds)

            response = service.users().messages().list(
                userId="me",
                q="newer_than:14d",
                maxResults=100,
            ).execute()

            messages = response.get("messages", [])
            for msg_item in messages:
                msg_id = msg_item["id"]
                raw_data = service.users().messages().get(
                    userId="me",
                    id=msg_id,
                    format="raw",
                ).execute()
                import base64
                msg_bytes = base64.urlsafe_b64decode(raw_data["raw"].encode("ASCII"))
                msg = email_lib.message_from_bytes(msg_bytes)
                res = self.process_message(msg)
                if res.get("type") == "bounce":
                    bounces_count += 1
                    details.append(res)
                elif res.get("type") == "reply":
                    replies_count += 1
                    details.append(res)

        except Exception as exc:
            logger.exception("Gmail API sync error: %s", exc)
            return {
                "status": "error",
                "error": str(exc),
                "replies_detected": replies_count,
                "bounces_detected": bounces_count,
                "details": details,
            }

        return {
            "status": "success",
            "checked": len(details),
            "replies": replies_count,
            "bounces": bounces_count,
            "replies_detected": replies_count,
            "bounces_detected": bounces_count,
            "details": details,
        }

    def process_message(
        self,
        msg: email_lib.message.Message,
        user_email: str = "",
        defer_sentiment: bool = False,
        allow_rescan: bool = False,
    ) -> dict[str, Any]:
        """
        Parses an individual email message and checks if it matches a bounce or reply.
        Returns match summary dictionary.
        """
        sender = decode_mime_header(msg.get("From", ""))
        sender_clean = clean_email_str(sender)
        subject = decode_mime_header(msg.get("Subject", ""))
        body = extract_text_body(msg)
        message_id = (msg.get("Message-ID", "") or "").strip()

        # CRITICAL GUARD: Never treat our own sent emails or follow-ups as inbound replies!
        self_emails = _get_self_emails(user_email)
        if sender_clean in self_emails:
            return {"type": "ignored_self"}
        if message_id and OutboundEmail.objects.filter(message_id__in=[message_id, message_id.strip("<>")]).exists():
            return {"type": "ignored_self"}

        # 1. Check for Bounce / Undeliverable notification
        if is_bounce_email(sender, subject, body):
            bounced_email, reason = extract_bounce_details(msg, body, user_email=user_email)
            if bounced_email:
                target = Client.objects.filter(email__iexact=bounced_email).first()
                if target and target.status != Client.Status.BOUNCED:
                    with transaction.atomic():
                        target.status = Client.Status.BOUNCED
                        target.bounced_at = timezone.now()
                        target.bounce_reason = reason
                        # De-register pending follow-ups
                        target.next_followup_due_at = None
                        target.next_followup_at = None
                        target.save(
                            update_fields=[
                                "status",
                                "bounced_at",
                                "bounce_reason",
                                "next_followup_due_at",
                                "next_followup_at",
                                "updated_at",
                            ]
                        )

                        ActionLog.objects.create(
                            client=target,
                            notes=f"Flagged as Bounced: {reason}",
                        )
                    logger.info("Marked target %s (%s) as BOUNCED: %s", target.contact_person, target.email, reason)
                    return {
                        "type": "bounce",
                        "target_id": target.pk,
                        "email": target.email,
                        "name": target.contact_person,
                        "reason": reason,
                    }

        # 2. Check for Genuine Reply from Contacted Targets
        in_reply_to = (msg.get("In-Reply-To", "") or "").strip()
        references = (msg.get("References", "") or "").strip()
        referenced_ids = re.findall(r"<[^>]+>", f"{in_reply_to} {references}")

        matched_client = None
        outbound = None

        if referenced_ids:
            outbound = (
                OutboundEmail.objects.filter(
                    message_id__in=referenced_ids,
                    status=OutboundEmail.DeliveryStatus.SENT,
                )
                .select_related("client")
                .first()
            )
            if outbound and outbound.client:
                matched_client = outbound.client

        if not matched_client:
            # Fallback to Message-ID lookup on Client model
            for ref_id in referenced_ids:
                client = Client.objects.filter(last_message_id=ref_id).first()
                if client:
                    matched_client = client
                    break

        if not matched_client:
            # Match by sender email
            sender_emails = EMAIL_REGEX.findall(sender)
            for s_email in sender_emails:
                client = Client.objects.filter(
                    email__iexact=s_email.strip(),
                ).first()
                if client:
                    matched_client = client
                    break

        if not matched_client and subject.strip().lower().startswith("re:"):
            # Layer 3: Subject + Institutional Root Domain Fallback
            sender_clean = clean_email_str(sender)
            user_clean = clean_email_str(user_email or getattr(settings, "EMAIL_HOST_USER", ""))
            if sender_clean and sender_clean != user_clean:
                incoming_root = _extract_root_domain(sender_clean)
                clean_incoming_subj = _strip_reply_prefixes(subject)
                if incoming_root and clean_incoming_subj:
                    active_qs = Client.objects.filter(
                        status__in=[
                            "SENT",
                            "FOLLOWUP_SENT",
                            Client.Status.INITIAL_SENT,
                            Client.Status.FOLLOWUP_SENT,
                            Client.Status.PINGED,
                            Client.Status.SENDING,
                            Client.Status.FOLLOWUP_READY,
                            Client.Status.FOLLOW_UP,
                        ]
                    )
                    for cand in active_qs:
                        if _extract_root_domain(cand.email) != incoming_root:
                            continue
                        norm_draft = _strip_reply_prefixes(cand.draft_subject)
                        if norm_draft and (norm_draft in clean_incoming_subj or clean_incoming_subj in norm_draft):
                            matched_client = cand
                            break

        if matched_client:
            date_str = msg.get("Date", "")
            try:
                received_at = parsedate_to_datetime(date_str)
            except Exception:
                received_at = timezone.now()
            if timezone.is_naive(received_at):
                received_at = timezone.make_aware(received_at)

            # Avoid recording duplicate reply or re-running LLM sentiment on already-replied targets
            reply_exists = EmailReply.objects.filter(message_id=message_id).exists() if message_id else False
            was_already_replied = bool(
                matched_client.has_replied or matched_client.status == Client.Status.REPLIED
            )
            if was_already_replied and reply_exists:
                if allow_rescan:
                    return {
                        "type": "rescan_reply",
                        "target_id": matched_client.pk,
                        "email": matched_client.email,
                        "name": matched_client.contact_person,
                        "company": matched_client.company_name,
                        "subject": subject,
                        "body": body,
                        "snippet": body[:100],
                        "reply_id": None,
                    }
                return {"type": "already_replied"}

            created_reply_id = None
            with transaction.atomic():
                if not was_already_replied:
                    matched_client.status = Client.Status.REPLIED
                    matched_client.has_replied = True
                    matched_client.replied_at = received_at
                    matched_client.last_reply_at = received_at
                    matched_client.reply_snippet = body[:300].strip()
                    # De-register pending follow-ups
                    matched_client.next_followup_due_at = None
                    matched_client.next_followup_at = None
                    matched_client.save(
                        update_fields=[
                            "status",
                            "has_replied",
                            "replied_at",
                            "last_reply_at",
                            "reply_snippet",
                            "next_followup_due_at",
                            "next_followup_at",
                            "updated_at",
                        ]
                    )

                if not reply_exists and message_id:
                    if defer_sentiment:
                        sentiment = matched_client.sentiment or "Unknown"
                        sentiment_summary = "Pending batched classification"
                    elif was_already_replied and matched_client.sentiment and matched_client.sentiment != "Unknown":
                        sentiment = matched_client.sentiment
                        sentiment_summary = "Already classified"
                    else:
                        from outreach.tasks import _analyze_reply_sentiment

                        sentiment, sentiment_summary = _analyze_reply_sentiment(
                            body, matched_client.company_name
                        )
                        if not matched_client.sentiment or matched_client.sentiment == "Unknown":
                            matched_client.sentiment = sentiment
                            matched_client.save(update_fields=["sentiment", "updated_at"])
                    created_reply = EmailReply.objects.create(
                        client=matched_client,
                        outbound_email=outbound,
                        subject=subject,
                        body=body,
                        received_at=received_at,
                        sentiment=sentiment,
                        sentiment_summary=sentiment_summary,
                        message_id=message_id,
                    )
                    created_reply_id = created_reply.pk

                if not was_already_replied:
                    ActionLog.objects.create(
                        client=matched_client,
                        notes=f"Inbound reply received from {matched_client.email}",
                    )

            logger.info("Marked target %s (%s) as REPLIED", matched_client.contact_person, matched_client.email)
            return {
                "type": "reply",
                "target_id": matched_client.pk,
                "email": matched_client.email,
                "name": matched_client.contact_person,
                "company": matched_client.company_name,
                "subject": subject,
                "body": body,
                "snippet": body[:100],
                "reply_id": created_reply_id,
            }

        return {"type": "ignored"}


# Module-level convenience function
def sync_inbox(user_profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute complete inbox scan for bounces and replies."""
    return sync_inbound_emails(user_profile)


def _resolve_imap_credentials(user_profile: dict[str, Any] | None = None) -> tuple[str, str, str, int]:
    """Resolve IMAP credentials from user_profile, Django settings, or local mailbox."""
    user = (
        (user_profile.get("mailbox_email") if user_profile else "")
        or getattr(settings, "EMAIL_HOST_USER", "")
        or getattr(settings, "IMAP_EMAIL", "")
    )
    password = (
        (user_profile.get("mailbox_password") if user_profile else "")
        or getattr(settings, "EMAIL_HOST_PASSWORD", "")
        or getattr(settings, "IMAP_PASSWORD", "")
    )
    host = (
        (user_profile.get("imap_host") if user_profile else "")
        or getattr(settings, "IMAP_HOST", "imap.gmail.com")
    )
    port = int(
        (user_profile.get("imap_port") if user_profile else 0)
        or getattr(settings, "IMAP_PORT", 993)
    )

    if not user or not password:
        try:
            from outreach.tasks import _resolve_sender_profile
            sp = _resolve_sender_profile()
            user = user or sp.get("mailbox_email", "")
            password = password or sp.get("mailbox_password", "")
            host = host or sp.get("imap_host", "imap.gmail.com")
            port = port or int(sp.get("imap_port", 993))
        except Exception:
            pass

    return user, password, host, port


def _format_window_label(lookback_days: int | None) -> str:
    """Human-readable label for IMAP sync lookback window."""
    if lookback_days is None or int(lookback_days) <= 0:
        return "All time"
    days = int(lookback_days)
    labels = {
        1: "Last 24 hrs",
        3: "Last 3 days",
        7: "Last 7 days",
        14: "Last 14 days",
        30: "Last 30 days",
    }
    return labels.get(days, f"Last {days} days")


def _strip_json_fences(raw_text: str) -> str:
    """Remove optional ```json ... ``` markdown fences from LLM output."""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _classify_replies_batch_with_gemini(
    reply_items: list[dict[str, Any]],
    batch_size: int = 15,
) -> dict[int, dict[str, Any]]:
    """
    Step 1 — Batched Sentiment & Warm Lead Classification (GEMINI_LITE_MODEL).
    Groups up to `batch_size` matched replies in a single prompt and returns a
    dict keyed by `target_id` with `is_warm_lead`, `sentiment`, and `reply_summary`.
    """
    if not reply_items:
        return {}

    from google.genai import types
    from outreach.tasks import _gemini_lite_model_name, _new_gemini_client

    lite_model = getattr(settings, "GEMINI_LITE_MODEL", "") or _gemini_lite_model_name() or "gemini-3.5-flash-lite"
    results_map: dict[int, dict[str, Any]] = {}

    # Deduplicate by target_id preserving latest
    deduped: dict[int, dict[str, Any]] = {}
    for item in reply_items:
        tid = item.get("target_id")
        if tid is not None:
            deduped[int(tid)] = item
    unique_items = list(deduped.values())

    for idx in range(0, len(unique_items), batch_size):
        batch = unique_items[idx : idx + batch_size]
        payload_lines = []
        for entry in batch:
            tid = entry["target_id"]
            name = entry.get("name") or "Professor"
            company = entry.get("company") or ""
            subj = (entry.get("subject") or "")[:120]
            body = (entry.get("body") or entry.get("snippet") or "")[:800].replace("\n", " ")
            payload_lines.append(
                f'- target_id: {tid} | Name: {name} | Org: {company} | Subject: "{subj}" | Body: "{body}"'
            )

        prompt = (
            "You are analyzing corporate sponsorship replies to Optima (IIT Kharagpur) outreach emails.\n"
            "Classify each reply below into EXACTLY ONE of three outcome tags: "
            '"Interested", "Positive", or "Not Interested".\n'
            "Return ONLY a JSON array (no markdown) with objects matching:\n"
            '[{"target_id": <int>, "is_warm_lead": <bool>, "sentiment": "Interested" | "Positive" | "Not Interested", "reply_summary": "<10-word summary>"}]\n\n'
            "Rules:\n"
            '- "Interested" (is_warm_lead=true): Asks for brochure/pricing/deliverables, proposes a call/meeting, or expresses interest in sponsoring or hosting an event, hackathon, workshop, or campus stall.\n'
            '- "Positive" (is_warm_lead=true): Warm or encouraging response, forwards to marketing/brand/campus team, or asks to reconnect closer to fest dates.\n'
            '- "Not Interested" (is_warm_lead=false): No budget this year, not sponsoring college fests, polite decline, or out-of-office with no interest.\n'
            "- Keep reply_summary concise (~10 words or 1 short sentence).\n\n"
            "Replies:\n" + "\n".join(payload_lines)
        )

        logger.info("[LLM] Calling %s for batched_warm_lead_sentiment (count=%d)", lite_model, len(batch))
        try:
            ai_client = _new_gemini_client()
            response = ai_client.models.generate_content(
                model=lite_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.1,
                    response_mime_type="application/json",
                ),
            )
            raw = _strip_json_fences(getattr(response, "text", "") or "")
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                for row in parsed:
                    if not isinstance(row, dict) or "target_id" not in row:
                        continue
                    tid = int(row["target_id"])
                    raw_sent = str(row.get("sentiment") or "").strip().lower()
                    if "not interested" in raw_sent or "declin" in raw_sent or "reject" in raw_sent:
                        norm_sent = "Not Interested"
                        is_warm = False
                    elif "interested" in raw_sent:
                        norm_sent = "Interested"
                        is_warm = True
                    elif "positive" in raw_sent or "warm" in raw_sent:
                        norm_sent = "Positive"
                        is_warm = True
                    elif bool(row.get("is_warm_lead", False)):
                        norm_sent = "Positive"
                        is_warm = True
                    else:
                        norm_sent = "Not Interested"
                        is_warm = False
                    results_map[tid] = {
                        "is_warm_lead": is_warm,
                        "sentiment": norm_sent,
                        "reply_summary": str(row.get("reply_summary") or "")[:500].strip(),
                    }
        except Exception as exc:
            logger.warning("Batched reply sentiment classification failed: %s", exc)

    return results_map


def _generate_professor_work_brief(target: Client) -> str:
    """
    Step 2 — Sponsor Synergy & Pitch Brief (GEMINI_MEDIUM_MODEL, repurposing professor_work_brief).
    Uses Google Search grounding if available to generate a concise 2-3 bullet
    Sponsor Synergy Brief for warm corporate leads (Interested / Positive).
    """
    from google.genai import types
    from outreach.tasks import _new_gemini_client

    medium_model = getattr(settings, "GEMINI_MEDIUM_MODEL", "") or "gemini-3.8-flash"
    industry_cat = getattr(target, "industry_category", "") or target.industry or "Corporate"
    prompt = (
        f"Generate a concise Sponsor Synergy Brief (2-3 crisp bullets, under 95 words total) for the Optima 2027 (IIT Kharagpur, Dept. of Industrial & Systems Engineering) Sponsorship team preparing for a pitch call with:\n"
        f"- Brand / Company: {target.company_name}\n"
        f"- Contact: {target.contact_person} ({target.title or 'Brand / Partnerships Lead'})\n"
        f"- Industry Category: {industry_cat}\n"
        f"- Sub-Sector / Notes: {target.industry or ''} {target.recent_papers_or_products or ''} {target.keywords or ''}\n"
        f"- Reply Snippet: {target.reply_snippet or 'N/A'}\n\n"
        "Include strictly 3 short bullets:\n"
        "1. Flagship products / youth or tech market positioning\n"
        "2. Best-fit Optima deliverable (e.g., Title/Event Sponsor, On-Campus Experience Stall, Case Competition / Hackathon Partner, or Workshop Partner)\n"
        "3. Suggested sponsorship tier or high-impact talking point for the call\n"
        "Be factual, concrete, and concise; no fluff."
    )

    logger.info("[LLM] Calling %s for sponsor_synergy_brief (target_id=%s)", medium_model, target.pk)
    try:
        ai_client = _new_gemini_client()
        try:
            response = ai_client.models.generate_content(
                model=medium_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.2,
                    max_output_tokens=500,
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                ),
            )
        except Exception as search_exc:
            logger.info("Google Search grounding unavailable for sponsor synergy brief (%s); retrying plain.", search_exc)
            response = ai_client.models.generate_content(
                model=medium_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.2,
                    max_output_tokens=500,
                ),
            )
        return (getattr(response, "text", "") or "").strip()
    except Exception as exc:
        logger.warning("Sponsor synergy brief generation failed for target %s: %s", target.pk, exc)
        return ""


_generate_sponsor_synergy_brief = _generate_professor_work_brief


def get_interested_positive_targets_qs():
    """
    Strict queryset for Interested & Positive professors (excluding Not Interested / Declined).
    Includes legacy rows where `sentiment` is Interested/Positive and `reply_sentiment` is Unknown.
    Used across navbar counter, /interested-leads/ view, and AI priority ranking.
    """
    from django.db.models import Q

    return (
        Target.objects.filter(
            Q(status__in=[Client.Status.REPLIED, Client.Status.MEETING_SET, "Replied", "REPLIED", "Meeting Set"])
            | Q(has_replied=True)
        )
        .filter(
            Q(reply_sentiment__in=["Interested", "Positive"])
            | (Q(reply_sentiment__in=["", "Unknown"]) & Q(sentiment__in=["Interested", "Positive"]))
            | (Q(is_warm_lead=True) & ~Q(reply_sentiment__in=["Not Interested", "Declined"]))
        )
    )


def rank_warm_leads_by_priority() -> dict[str, Any]:
    """
    One-Click AI Sponsor Priority Ranking (GEMINI_FRONTIER_MODEL).
    Strictly ranks ONLY Interested & Positive corporate sponsor leads based on:
      1. Brand prestige & sponsorship budget potential
      2. Explicit buying intent in their reply
      3. Fit with Optima's core pillars (Stalls, Hackathons/Case Studies, Workshops, Seminars).
    """
    from google.genai import types
    from outreach.models import Profile
    from outreach.tasks import _new_gemini_client

    # Clear any stale rank on Not Interested / Declined targets
    Target.objects.filter(
        reply_sentiment__in=["Not Interested", "Declined"],
        priority_rank__isnull=False,
    ).update(priority_rank=None, priority_reason=None)

    warm_leads = list(get_interested_positive_targets_qs().order_by("pk"))
    if not warm_leads:
        return {
            "status": "success",
            "ranked_count": 0,
            "rankings": [],
            "message": "No Interested or Positive warm sponsors found to rank yet. Sync or rescan your inbox first.",
        }

    profile = Profile.get_active_profile()
    fest_summary = (
        f"Fest: {getattr(profile, 'fest_edition', 'Optima 2027')}, IIT Kharagpur "
        f"(Department of Industrial & Systems Engineering). "
        f"Overview: {getattr(profile, 'core_bio', '')}. "
        f"Core Sponsorship Pillars: Title/Major Sponsorship, On-Campus Stalls & Product Sampling, "
        f"Hackathons & Case Study Competitions, Hands-on Workshops & Seminars."
    )

    lead_lines = []
    for lead in warm_leads:
        industry_cat = getattr(lead, "industry_category", "") or lead.industry or "Other"
        lead_lines.append(
            f"- target_id: {lead.pk} | Brand: {lead.company_name} ({industry_cat}) | Contact: {lead.contact_person} ({lead.title or 'Lead'}) "
            f"| Outcome: {lead.reply_sentiment} | Reply: {lead.reply_snippet or 'N/A'} "
            f"| Synergy Brief: {(lead.professor_work_brief or lead.recent_papers_or_products or 'N/A')[:320]}"
        )

    frontier_model = getattr(settings, "GEMINI_FRONTIER_MODEL", "") or "gemini-4-hydrogen"
    prompt = (
        "You are an expert corporate sponsorship & brand partnerships strategist for Optima, IIT Kharagpur.\n"
        "Rank ALL warm sponsor leads below from #1 (highest priority) to N based strictly on:\n"
        "1. Brand prestige & sponsorship budget potential\n"
        "2. Explicit buying intent in their reply (e.g., asking for brochure/pricing/call vs. soft forward)\n"
        "3. Fit with Optima's core pillars (On-Campus Stalls, Hackathons/Case Studies, Workshops, Seminars).\n"
        "Return ONLY a JSON array (no markdown) sorted by rank ascending:\n"
        '[{"target_id": <int>, "rank": <int>, "reason": "<crisp 1-line sponsorship priority rationale under 160 chars>"}]\n\n'
        f"Optima Fest Context:\n{fest_summary}\n\n"
        "Warm Sponsor Leads:\n" + "\n".join(lead_lines)
    )

    logger.info("[LLM] Calling %s for rank_warm_sponsors_priority (count=%d)", frontier_model, len(warm_leads))
    ai_client = _new_gemini_client()
    try:
        response = ai_client.models.generate_content(
            model=frontier_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.1,
                max_output_tokens=2048,
                response_mime_type="application/json",
                thinking_config=types.ThinkingConfig(thinking_level="LOW"),
            ),
        )
    except Exception:
        response = ai_client.models.generate_content(
            model=frontier_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.1,
                max_output_tokens=2048,
                response_mime_type="application/json",
            ),
        )
    raw = _strip_json_fences(getattr(response, "text", "") or "")
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise ValueError("Expected JSON array from AI sponsor priority ranking.")

    lead_by_id = {lead.pk: lead for lead in warm_leads}
    saved_rankings: list[dict[str, Any]] = []
    for idx, item in enumerate(parsed, start=1):
        if not isinstance(item, dict) or "target_id" not in item:
            continue
        tid = int(item["target_id"])
        target = lead_by_id.get(tid)
        if not target:
            continue
        rank_val = int(item.get("rank") or idx)
        reason_val = str(item.get("reason") or "High-potential sponsor fit for Optima.")[:255].strip()
        target.priority_rank = rank_val
        target.priority_reason = reason_val
        target.save(update_fields=["priority_rank", "priority_reason", "updated_at"])
        saved_rankings.append({"target_id": tid, "rank": rank_val, "reason": reason_val})

    return {
        "status": "success",
        "model": frontier_model,
        "ranked_count": len(saved_rankings),
        "rankings": saved_rankings,
        "message": f"Ranked {len(saved_rankings)} warm sponsor(s) using {frontier_model}.",
    }


def _apply_batched_warm_lead_enrichment(
    reply_candidates: list[dict[str, Any]],
    results: dict[str, Any],
) -> None:
    """
    Runs Step 1 (GEMINI_LITE_MODEL batched sentiment) and Step 2 (GEMINI_MEDIUM_MODEL
    professor work brief) for matched replies in a chunk.
    """
    if not reply_candidates:
        return

    sentiment_map = _classify_replies_batch_with_gemini(reply_candidates, batch_size=15)
    warm_targets: list[Client] = []

    for tid, info in sentiment_map.items():
        target = Client.objects.filter(pk=tid).first()
        if not target:
            continue
        is_warm = bool(info.get("is_warm_lead", False))
        rep_sent = info.get("sentiment") or "Neutral / Info"
        rep_sum = info.get("reply_summary") or ""

        target.is_warm_lead = is_warm
        target.reply_sentiment = rep_sent
        if rep_sum:
            target.reply_snippet = rep_sum

        # Sync legacy sentiment field cleanly
        if rep_sent == "Interested":
            target.sentiment = Client.Sentiment.INTERESTED
        elif rep_sent == "Positive":
            target.sentiment = Client.Sentiment.POSITIVE
        else:
            target.sentiment = Client.Sentiment.NOT_INTERESTED
            target.priority_rank = None
            target.priority_reason = None

        target.save(
            update_fields=[
                "is_warm_lead",
                "reply_sentiment",
                "reply_snippet",
                "sentiment",
                "priority_rank",
                "priority_reason",
                "updated_at",
            ]
        )

        # Update any newly created EmailReply rows in this chunk
        for cand in reply_candidates:
            if cand.get("target_id") == tid and cand.get("reply_id"):
                EmailReply.objects.filter(pk=cand["reply_id"]).update(
                    sentiment=target.sentiment,
                    sentiment_summary=rep_sum or rep_sent,
                )

        if is_warm:
            results["warm_leads"] = results.get("warm_leads", 0) + 1
            if not (target.professor_work_brief or "").strip():
                warm_targets.append(target)

    # Step 2: Professor Work Briefs using GEMINI_MEDIUM_MODEL (gemini-3.8-flash)
    for target in warm_targets:
        brief = _generate_professor_work_brief(target)
        if brief:
            target.professor_work_brief = brief
            target.save(update_fields=["professor_work_brief", "updated_at"])


def init_inbound_sync(
    user_profile: dict[str, Any] | None = None,
    lookback_days: int | None = 7,
) -> dict[str, Any]:
    """
    Step 1 & 2 of Chunked Inbox Sync:
    Connects to IMAP server, selects '[Gmail]/All Mail' (or 'INBOX') readonly,
    applies the configurable lookback_days SINCE filter, and returns the exact list
    of matching IMAP UIDs for chunked scanning (no hardcoded 150-message cap).
    """
    window_label = _format_window_label(lookback_days)
    user, password, host, port = _resolve_imap_credentials(user_profile)
    if not user or not password:
        return {
            "status": "error",
            "success": False,
            "error": "IMAP Login Failed: Mailbox email or app password is not configured.",
            "uids": [],
            "msg_nums": [],
            "total": 0,
            "window_label": window_label,
        }

    try:
        timeout = int(getattr(settings, "IMAP_TIMEOUT_SECONDS", 30))
        mail = imaplib.IMAP4_SSL(host, port, timeout=timeout)
        mail.login(user, password)
    except Exception as e:
        return {
            "status": "error",
            "success": False,
            "error": f"IMAP Login Failed: {str(e)}",
            "uids": [],
            "msg_nums": [],
            "total": 0,
            "window_label": window_label,
        }

    folder_used = '"[Gmail]/All Mail"'
    status, _ = mail.select('"[Gmail]/All Mail"', readonly=True)
    if status != "OK":
        folder_used = "[Gmail]/All Mail"
        status, _ = mail.select("[Gmail]/All Mail", readonly=True)
    if status != "OK":
        folder_used = "INBOX"
        status, _ = mail.select("INBOX", readonly=True)

    search_criteria = build_imap_search_criteria(lookback_days)
    uid_res = mail.uid("SEARCH", None, search_criteria)
    if isinstance(uid_res, tuple) and len(uid_res) == 2 and isinstance(uid_res[0], str):
        status, data = uid_res
    else:
        status, data = mail.search(None, search_criteria)

    if status != "OK" or not data or not data[0]:
        folder_used = "INBOX"
        mail.select("INBOX", readonly=True)
        uid_res = mail.uid("SEARCH", None, search_criteria)
        if isinstance(uid_res, tuple) and len(uid_res) == 2 and isinstance(uid_res[0], str):
            status, data = uid_res
        else:
            status, data = mail.search(None, search_criteria)

    try:
        mail.logout()
    except Exception:
        pass

    if status != "OK" or not data or not data[0]:
        return {
            "status": "success",
            "success": True,
            "folder": folder_used,
            "lookback_days": lookback_days,
            "window_label": window_label,
            "imap_search": search_criteria,
            "uids": [],
            "msg_nums": [],
            "total": 0,
        }

    raw_uids = [
        n.decode("utf-8", errors="ignore") if isinstance(n, bytes) else str(n)
        for n in data[0].split()
    ]
    # Preserve exact count without 150-message truncation; newest first
    uid_list = list(reversed(raw_uids))
    return {
        "status": "success",
        "success": True,
        "folder": folder_used,
        "lookback_days": lookback_days,
        "window_label": window_label,
        "imap_search": search_criteria,
        "uids": uid_list,
        "msg_nums": uid_list,
        "total": len(uid_list),
    }


def sync_inbound_emails_chunk(
    msg_nums: list[str],
    folder: str = '"[Gmail]/All Mail"',
    user_profile: dict[str, Any] | None = None,
    rescan_warm_leads: bool = False,
) -> dict[str, Any]:
    """
    Step 3 of Chunked Inbox Sync:
    1. Fetches headers (From, Subject, In-Reply-To, References, Date, Message-ID) in a
       single batched UID FETCH call.
    2. Immediately skips self-emails & unrelated senders BEFORE downloading full bodies.
    3. Downloads full RFC822 only for candidate bounces/replies.
    4. Runs batched warm-lead sentiment (GEMINI_LITE_MODEL) & professor work briefs
       (GEMINI_MEDIUM_MODEL) on matched replies.
    """
    results: dict[str, Any] = {
        "status": "success",
        "success": True,
        "checked": 0,
        "replies": 0,
        "bounces": 0,
        "warm_leads": 0,
        "skipped_unrelated": 0,
        "errors": [],
        "details": [],
    }
    if not msg_nums:
        return results

    user, password, host, port = _resolve_imap_credentials(user_profile)
    if not user or not password:
        results["status"] = "error"
        results["success"] = False
        results["errors"].append("IMAP Login Failed: Mailbox email or app password is not configured.")
        return results

    try:
        timeout = int(getattr(settings, "IMAP_TIMEOUT_SECONDS", 30))
        mail = imaplib.IMAP4_SSL(host, port, timeout=timeout)
        mail.login(user, password)
    except Exception as e:
        results["status"] = "error"
        results["success"] = False
        results["errors"].append(f"IMAP Login Failed: {str(e)}")
        return results

    status, _ = mail.select(folder, readonly=True)
    if status != "OK":
        status, _ = mail.select('"[Gmail]/All Mail"', readonly=True)
    if status != "OK":
        mail.select("INBOX", readonly=True)

    # Pre-load lookup sets for token-saving header-only filtering
    self_emails = _get_self_emails(user)
    known_target_emails = {
        e.strip().lower() for e in Client.objects.values_list("email", flat=True) if e
    }
    known_root_domains = {
        _extract_root_domain(e) for e in known_target_emails if _extract_root_domain(e)
    }
    known_outbound_ids = set(
        OutboundEmail.objects.filter(status=OutboundEmail.DeliveryStatus.SENT)
        .exclude(message_id="")
        .values_list("message_id", flat=True)
    )
    known_client_ids = set(
        Client.objects.exclude(last_message_id="").values_list("last_message_id", flat=True)
    )
    all_known_ref_ids = {m.strip() for m in (known_outbound_ids | known_client_ids) if m}

    clean_uids = [str(u).strip() for u in msg_nums if str(u).strip()]
    uid_set = ",".join(clean_uids)
    candidate_uids: list[str] = []
    use_uid_protocol = True

    header_res = mail.uid(
        "FETCH",
        uid_set,
        "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT IN-REPLY-TO REFERENCES DATE MESSAGE-ID)])",
    )
    if isinstance(header_res, tuple) and len(header_res) == 2 and isinstance(header_res[0], str):
        hdr_status, hdr_data = header_res
        if hdr_status == "OK" and hdr_data:
            for item in hdr_data:
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                meta_bytes, raw_hdr = item[0], item[1]
                if not isinstance(raw_hdr, (bytes, bytearray)):
                    continue
                uid_match = re.search(rb"UID\s+(\d+)", meta_bytes or b"")
                uid_val = uid_match.group(1).decode("utf-8") if uid_match else ""
                hdr_msg = email_lib.message_from_bytes(raw_hdr)
                results["checked"] += 1

                sender = decode_mime_header(hdr_msg.get("From", ""))
                sender_clean = clean_email_str(sender)
                subject = decode_mime_header(hdr_msg.get("Subject", ""))
                msg_id = (hdr_msg.get("Message-ID", "") or "").strip()

                if sender_clean in self_emails or (msg_id and msg_id in all_known_ref_ids):
                    results["skipped_unrelated"] += 1
                    continue

                in_reply_to = (hdr_msg.get("In-Reply-To", "") or "").strip()
                references = (hdr_msg.get("References", "") or "").strip()
                ref_ids = set(re.findall(r"<[^>]+>", f"{in_reply_to} {references}"))

                is_potential_bounce = is_bounce_email(sender, subject, "")
                is_known_sender = sender_clean in known_target_emails
                has_known_ref = bool(ref_ids & all_known_ref_ids)
                is_domain_re = (
                    subject.strip().lower().startswith("re:")
                    and _extract_root_domain(sender_clean) in known_root_domains
                )

                if is_potential_bounce or is_known_sender or has_known_ref or is_domain_re:
                    if uid_val:
                        candidate_uids.append(uid_val)
                else:
                    results["skipped_unrelated"] += 1
        else:
            candidate_uids = clean_uids
    else:
        # Fallback for legacy test mocks that only stub mail.fetch()
        use_uid_protocol = False
        candidate_uids = clean_uids

    tracker = InboundEmailTracker(method="imap")
    reply_candidates: list[dict[str, Any]] = []

    for uid_val in candidate_uids:
        try:
            if use_uid_protocol:
                _, msg_data = mail.uid("FETCH", uid_val, "(RFC822)")
            else:
                num_arg = uid_val.encode("utf-8") if isinstance(uid_val, str) else uid_val
                _, msg_data = mail.fetch(num_arg, "(RFC822)")
                results["checked"] += 1

            if not msg_data or not msg_data[0] or not isinstance(msg_data[0], tuple):
                continue
            msg = email_lib.message_from_bytes(msg_data[0][1])
            res = tracker.process_message(
                msg,
                user_email=user,
                defer_sentiment=True,
                allow_rescan=rescan_warm_leads,
            )
            if res.get("type") == "bounce":
                results["bounces"] += 1
                results["details"].append(res)
            elif res.get("type") in ("reply", "rescan_reply"):
                if res.get("type") == "reply":
                    results["replies"] += 1
                    results["details"].append(res)
                reply_candidates.append(res)
        except Exception:
            continue

    try:
        mail.logout()
    except Exception:
        pass

    # Step 1 & Step 2: Batched Sentiment (GEMINI_LITE_MODEL) & Work Briefs (GEMINI_MEDIUM_MODEL)
    _apply_batched_warm_lead_enrichment(reply_candidates, results)

    results["replies_detected"] = results["replies"]
    results["bounces_detected"] = results["bounces"]
    return results

