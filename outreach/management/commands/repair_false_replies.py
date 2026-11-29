"""
Management command to audit all contacts currently marked REPLIED against actual
external replies in Gmail '[Gmail]/All Mail' and EmailReply records, restoring
self-sent follow-up false positives back to FOLLOWUP_SENT or INITIAL_SENT
with zero data deletion.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import email as email_lib
import imaplib

from django.conf import settings
from django.core.management.base import BaseCommand

from outreach.models import Client, EmailReply, OutboundEmail
from outreach.services.inbound_tracker import (
    _extract_root_domain,
    _get_self_emails,
    _strip_reply_prefixes,
    clean_email_str,
    decode_mime_header,
)


def repair_false_positive_replies(stdout=None) -> dict[str, int]:
    """
    Audits all contacts marked REPLIED. Checks Gmail '[Gmail]/All Mail' (and
    stored non-self EmailReply records) for an actual inbound email FROM the contact
    (where From != user's own email).
    If no genuine external reply exists, restores status to FOLLOWUP_SENT or INITIAL_SENT.
    """
    self_emails = _get_self_emails()
    outbound_mids = set(
        OutboundEmail.objects.exclude(message_id="").values_list("message_id", flat=True)
    )
    outbound_mids |= {m.strip("<>") for m in outbound_mids if m}

    # 1. Connect to IMAP '[Gmail]/All Mail' and collect all external From addresses & external thread refs
    verified_external_senders: set[str] = set()
    verified_external_in_reply_to: set[str] = set()
    verified_external_domain_subjects: list[tuple[str, str]] = []

    user = getattr(settings, "EMAIL_HOST_USER", "") or getattr(settings, "IMAP_EMAIL", "")
    password = getattr(settings, "EMAIL_HOST_PASSWORD", "") or getattr(settings, "IMAP_PASSWORD", "")
    host = getattr(settings, "IMAP_HOST", "imap.gmail.com")
    port = int(getattr(settings, "IMAP_PORT", 993))

    if user and password:
        try:
            mail = imaplib.IMAP4_SSL(host, port, timeout=30)
            mail.login(user, password)
            st, _ = mail.select('"[Gmail]/All Mail"')
            if st != "OK":
                st, _ = mail.select("[Gmail]/All Mail")
            if st != "OK":
                mail.select("INBOX")

            since_date = (datetime.now() - timedelta(days=30)).strftime("%d-%b-%Y")
            st, data = mail.search(None, f'(SINCE "{since_date}")')
            if st == "OK" and data and data[0]:
                msg_nums = data[0].split()
                for num in msg_nums[-500:]:
                    try:
                        _, hdr_data = mail.fetch(
                            num,
                            "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT IN-REPLY-TO REFERENCES MESSAGE-ID)])",
                        )
                        if not hdr_data or not hdr_data[0]:
                            continue
                        raw_hdr = hdr_data[0][1]
                        if not isinstance(raw_hdr, bytes):
                            continue
                        msg = email_lib.message_from_bytes(raw_hdr)
                        from_addr = clean_email_str(decode_mime_header(msg.get("From", "")))
                        if not from_addr or from_addr in self_emails:
                            continue
                        if any(
                            b in from_addr
                            for b in ("mailer-daemon", "postmaster", "googlemail", "daemon@", "qmail-send", "mailrly", "noreply")
                        ):
                            continue
                        verified_external_senders.add(from_addr)
                        irt = (msg.get("In-Reply-To") or "").strip()
                        refs = (msg.get("References") or "").strip()
                        for tok in f"{irt} {refs}".split():
                            t_clean = tok.strip()
                            if t_clean:
                                verified_external_in_reply_to.add(t_clean)
                                verified_external_in_reply_to.add(t_clean.strip("<>"))
                        subj = decode_mime_header(msg.get("Subject", ""))
                        if subj.strip().lower().startswith("re:"):
                            verified_external_domain_subjects.append(
                                (_extract_root_domain(from_addr), _strip_reply_prefixes(subj))
                            )
                    except Exception:
                        continue
            try:
                mail.logout()
            except Exception:
                pass
        except Exception as exc:
            if stdout:
                stdout.write(f"IMAP scan warning (falling back to DB EmailReply audit): {exc}")

    # 2. Audit all Target/Client rows marked Replied
    replied_qs = Client.objects.filter(status__in=[Client.Status.REPLIED, "REPLIED", "Replied"])
    restored_count = 0
    kept_genuine_count = 0

    for target in replied_qs:
        target_email = (target.email or "").strip().lower()
        has_genuine_reply = False

        # Check A: Direct external sender in IMAP
        if target_email in verified_external_senders:
            has_genuine_reply = True

        # Check B: External reply referencing any of this target's sent Message-IDs in IMAP
        if not has_genuine_reply:
            target_mids = set(
                OutboundEmail.objects.filter(client=target)
                .exclude(message_id="")
                .values_list("message_id", flat=True)
            )
            if target.last_message_id:
                target_mids.add(target.last_message_id.strip())
            target_mids |= {m.strip("<>") for m in list(target_mids) if m}
            if target_mids & verified_external_in_reply_to:
                has_genuine_reply = True

        # Check C: External Re: from same institutional root domain in IMAP
        if not has_genuine_reply and target.draft_subject:
            t_root = _extract_root_domain(target_email)
            t_subj = _strip_reply_prefixes(target.draft_subject)
            if t_root and t_subj:
                for ext_root, ext_subj in verified_external_domain_subjects:
                    if ext_root == t_root and (t_subj in ext_subj or ext_subj in t_subj):
                        has_genuine_reply = True
                        break

        # Check D: Stored non-self EmailReply record in database
        ers = list(EmailReply.objects.filter(client=target).order_by("-received_at"))
        genuine_er = None
        for er in ers:
            mid = (er.message_id or "").strip()
            mid_clean = mid.strip("<>")
            body = (er.body or "").strip()
            is_self_mid = (
                mid in outbound_mids
                or mid_clean in outbound_mids
            )
            is_bounce_er = "** Address not found **" in body or "550 5.1.1" in body
            if not is_self_mid and not is_bounce_er:
                has_genuine_reply = True
                genuine_er = er
                break

        # Check E: Contact with no EmailReply rows whose reply_snippet is a genuine external reply
        if not has_genuine_reply and not ers and target.reply_snippet:
            snip = target.reply_snippet.strip()
            if not any(
                snip.startswith(p)
                for p in ("Dear Professor", "Hello Professor", "Hi ", "I wanted to", "I understand")
            ):
                has_genuine_reply = True

        if has_genuine_reply:
            kept_genuine_count += 1
            # If reply_snippet was overwritten by a later self-sent follow-up, restore genuine snippet
            if genuine_er and genuine_er.body:
                clean_gen_snip = genuine_er.body[:300].strip()
                if target.reply_snippet != clean_gen_snip and (
                    (target.reply_snippet or "").startswith("Dear Professor")
                    or (target.reply_snippet or "").startswith("Hello Professor")
                ):
                    target.reply_snippet = clean_gen_snip
                    target.replied_at = genuine_er.received_at or target.replied_at
                    target.save(update_fields=["reply_snippet", "replied_at", "updated_at"])
        else:
            new_status = (
                Client.Status.FOLLOWUP_SENT
                if (target.followup_stage > 0 or target.followup_count > 0)
                else Client.Status.INITIAL_SENT
            )
            target.status = new_status
            target.replied_at = None
            target.has_replied = False
            target.reply_snippet = ""
            target.last_reply_at = None
            if target.last_contacted_at and target.followup_stage < Client.FollowupStage.COMPLETED:
                due_dt = target.compute_next_due_date(
                    target.followup_stage, reference_time=target.last_contacted_at
                )
                target.next_followup_due_at = due_dt
                target.next_followup_at = due_dt
            target.save(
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
            restored_count += 1
            if stdout:
                stdout.write(
                    f"Restored false-positive reply: {target.contact_person} <{target.email}> -> {new_status} (stage={target.followup_stage})"
                )

    return {"restored": restored_count, "kept_genuine": kept_genuine_count}


class Command(BaseCommand):
    help = "Audit REPLIED contacts and restore self-sent follow-up false positives to FOLLOWUP_SENT or INITIAL_SENT."

    def handle(self, *args, **options):
        summary = repair_false_positive_replies(stdout=self.stdout)
        self.stdout.write(
            self.style.SUCCESS(
                f"Done! Restored {summary['restored']} false-positive contact(s); preserved {summary['kept_genuine']} genuine replied contact(s)."
            )
        )
