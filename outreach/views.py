import csv
from datetime import timedelta
import io
import json
from pathlib import Path
import re

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Max, Q
from django.http import FileResponse, Http404, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods

from .context_engine import (
    DEFAULT_PROFILE_PATH,
    build_tier1_candidate_context,
    extract_candidate_profile_from_cv,
    load_candidate_profile,
    resolve_cv_attachment_path,
    resolve_cv_delivery_mode,
)
from .forms import (
    CampaignLaunchForm,
    ClientForm,
    ClientStatusForm,
    ContactImportForm,
    LinkedInReachoutForm,
    MailboxSettingsForm,
    OutreachCampaignForm,
    PromptStudioTestForm,
)
from .models import (
    CampaignRun,
    CandidateProfile,
    Client,
    EmailReply,
    LinkedInReachout,
    OutreachCampaign,
    PromptTemplate,
    Target,
    get_calendar_days_since_last_contact,
)
from .prompt_registry import (
    get_active_prompts,
    save_prompt_to_disk,
)
from .tasks import (
    _CONTACTED_STATUSES,
    _DEFAULT_BODY_TPL,
    _DEFAULT_SUBJECT_TPL,
    _EMAIL_RESPONSE_SCHEMA,
    _gemini_model_name,
    _generate_content_with_retry,
    _generate_initial_email_result,
    _is_vertex_configured,
    _new_gemini_client,
    _parse_structured_email_response,
    _resolve_sender_profile,
    parse_contact_name_and_salutation,
    get_local_mailbox,
    scan_inbox_for_replies_task,
    send_automated_pings,
    send_followups_task,
)


_MAX_IMPORT_ROWS = 5_000
_MAX_IMPORT_WARNINGS = 20


def _validate_local_mailbox():
    """Validate that the local operator mailbox is configured via UI or .env."""
    sender_profile = _resolve_sender_profile()
    if not sender_profile["mailbox_email"]:
        return (
            False,
            "Set your mailbox email in My Mailbox (or EMAIL_HOST_USER in .env) before sending or scanning mail.",
        )
    if not sender_profile["mailbox_password"]:
        return (
            False,
            "Set your mailbox app password in My Mailbox (or EMAIL_HOST_PASSWORD in .env) before sending or scanning mail.",
        )
    return True, ""


def _normalise_email(value):
    return (value or "").strip().lower()


# ---------------------------------------------------------------------------
# Flexible Multi-Format Contact Importer & Column Alias Definitions
# ---------------------------------------------------------------------------

EMAIL_ALIASES = (
    "email",
    "e-mail",
    "mail",
    "email address",
    "contact email",
    "primary email",
)

FULL_NAME_ALIASES = (
    "full name",
    "name",
    "professor name",
    "faculty name",
    "contact person",
    "contact name",
    "recipient name",
    "person",
)

FIRST_NAME_ALIASES = (
    "first name",
    "first",
    "given name",
    "fname",
)

LAST_NAME_ALIASES = (
    "last name",
    "last",
    "surname",
    "family name",
    "lname",
)

ORG_ALIASES = (
    "company / brand",
    "company/brand",
    "brand",
    "brand name",
    "company",
    "company name",
    "organization",
    "organization name",
    "org",
    "org name",
    "firm",
    "university",
    "university name",
    "institution",
    "institution name",
    "college",
    "college name",
    "school",
    "school name",
    "institute",
    "institute name",
)

DEPT_ALIASES = (
    "industry / sector",
    "industry/sector",
    "industry category",
    "industry",
    "sector",
    "domain",
    "vertical",
    "category",
    "department",
    "department name",
    "dept",
    "dept name",
    "discipline",
    "division",
    "division name",
    "field",
    "area",
)

RESEARCH_CONTEXT_ALIASES = (
    "notes / pitch context",
    "notes/pitch context",
    "pitch context",
    "company notes",
    "notes",
    "comments",
    "about",
    "description",
    "products",
    "recent papers or products",
    "research",
    "research focus",
    "research context",
    "research interests",
    "recent papers",
    "papers",
    "publications",
    "work",
    "abstract",
    "paper title",
)

TITLE_ALIASES = (
    "designation / role",
    "designation/role",
    "designation",
    "role",
    "title",
    "position",
    "job title",
)

ASSOCIATION_TYPE_ALIASES = (
    "association type",
    "association format",
    "pitch format",
    "sponsorship tier",
    "partnership type",
)

RESEARCH_LAB_ALIASES = (
    "research lab",
    "lab",
    "research group",
    "group",
    "lab name",
    "laboratory",
)

TARGET_TYPE_ALIASES = (
    "target type",
    "type",
    "track",
    "outreach track",
    "category",
)

EMAIL_STATUS_ALIASES = (
    "email status",
    "status",
    "verification status",
)

PHONE_ALIASES = (
    "work direct phone",
    "mobile phone",
    "phone",
    "corporate phone",
    "contact number",
    "mobile",
    "telephone",
)

WEBSITE_ALIASES = (
    "website",
    "web",
    "url",
    "homepage",
    "link",
)

LINKEDIN_ALIASES = (
    "person linkedin url",
    "person linkedin",
    "linkedin url",
    "linkedin",
    "profile url",
)

CITY_ALIASES = ("city", "location city")
STATE_ALIASES = ("state", "province", "region")
COUNTRY_ALIASES = ("country", "nation")
KEYWORDS_ALIASES = ("keywords", "tags", "skills")


def _canonical_key(name: str) -> str:
    """Normalize a header or alias to alphanumeric lowercase without spaces/punctuation."""
    return re.sub(r"[\s_\-]+", "", str(name or "")).casefold()


def _get_cell_value(row, canonical_lookup, aliases) -> str:
    """Return the first non-empty value matching any header alias."""
    for alias in aliases:
        col_name = canonical_lookup.get(_canonical_key(alias))
        if col_name is not None:
            val = row.get(col_name)
            if val is not None:
                s = str(val).strip()
                if s and s.lower() != "nan":
                    return s
    return ""


def _clean_url(val: str) -> str:
    """Normalize URL strings by prefixing https:// if scheme is missing."""
    val = (val or "").strip()
    if not val:
        return ""
    if not re.match(r"^https?://", val, re.IGNORECASE):
        val = f"https://{val}"
    return val


def _csv_cell(row, header_lookup, *candidate_headers):
    """Legacy helper: Return first matching column using case-insensitive headers."""
    for candidate in candidate_headers:
        actual_header = header_lookup.get(candidate.casefold())
        if actual_header is not None:
            return (row.get(actual_header) or "").strip()
    return ""


def normalize_industry_category(raw_value: str) -> str:
    """
    Normalize a free-text CSV Industry / Sector / Domain value into the closest
    canonical Client.IndustryCategory choice.
    """
    val = (raw_value or "").strip()
    if not val:
        return Client.IndustryCategory.OTHER

    lower = val.lower()
    # Exact match against canonical values first
    for choice_val, _ in Client.IndustryCategory.choices:
        if lower == choice_val.lower():
            return choice_val

    # Keyword heuristics ordered from specific to broad
    rules = (
        (Client.IndustryCategory.AUTOMOBILE, ("auto", "automobile", "automotive", "vehicle", "ev", "electric vehicle", "motors", "scooter", "car", "mobility", "two-wheeler", "two wheeler")),
        (Client.IndustryCategory.FOOD_BEVERAGE, ("food", "beverage", "drink", "energy drink", "snack", "qsr", "cafe", "restaurant", "dairy", "nutrition", "f&b", "fnb")),
        (Client.IndustryCategory.FMCG, ("fmcg", "cpg", "fast moving", "packaged goods", "personal care", "home care", "consumer goods")),
        (Client.IndustryCategory.EDTECH, ("edtech", "ed-tech", "education", "learning", "upskilling", "e-learning", "test prep", "academy", "coding")),
        (Client.IndustryCategory.ENTERTAINMENT_MEDIA, ("entertainment", "media", "ott", "streaming", "gaming", "music", "publishing", "broadcast", "film", "news")),
        (Client.IndustryCategory.SUPPLY_CHAIN, ("supply chain", "logistics", "freight", "warehousing", "delivery", "courier", "shipping", "fulfillment", "transportation")),
        (Client.IndustryCategory.FINANCE_FINTECH, ("fintech", "finance", "financial", "banking", "bank", "payments", "upi", "insurance", "wealth", "trading", "capital", "nbfc", "credit")),
        (Client.IndustryCategory.CONSULTING_ANALYTICS, ("consulting", "analytics", "advisory", "strategy", "management consulting", "data analytics", "operations research")),
        (Client.IndustryCategory.CONSUMER_LIFESTYLE, ("consumer", "lifestyle", "apparel", "fashion", "watches", "wearable", "d2c", "retail", "ecommerce", "e-commerce", "footwear", "electronics", "grooming", "travel", "aviation")),
        (Client.IndustryCategory.MANUFACTURING_INDUSTRIAL, ("manufacturing", "industrial", "heavy engineering", "steel", "chemicals", "machinery", "simulation", "energy", "infrastructure", "cement")),
        (Client.IndustryCategory.HEALTHCARE_PHARMA, ("health", "healthcare", "pharma", "pharmaceutical", "biotech", "medical", "hospital", "diagnostics", "medtech")),
        (Client.IndustryCategory.TECH_SOFTWARE, ("tech", "software", "saas", "ai", "ml", "cloud", "it", "developer", "data", "cybersecurity", "internet", "platform", "computer")),
    )
    for category, keywords in rules:
        for kw in keywords:
            if len(kw) <= 4 and kw.isalnum():
                if re.search(rf"\b{re.escape(kw)}\b", lower):
                    return category
            elif kw in lower:
                return category

    return Client.IndustryCategory.OTHER


def _normalize_association_type(raw_value: str, default_value: str = Client.AssociationType.AUTO) -> str:
    val = (raw_value or "").strip()
    if not val:
        return default_value or Client.AssociationType.AUTO
    lower = val.lower()
    for choice_val, _ in Client.AssociationType.choices:
        if lower == choice_val.lower():
            return choice_val
    if "title" in lower or "major" in lower:
        return Client.AssociationType.TITLE_MAJOR
    if "hack" in lower or "case" in lower or "comp" in lower:
        return Client.AssociationType.HACKATHON_CASE
    if "work" in lower or "seminar" in lower or "webinar" in lower:
        return Client.AssociationType.WORKSHOP_SEMINAR
    if "stall" in lower or "brand" in lower or "sampl" in lower:
        return Client.AssociationType.STALL_BRANDING
    return default_value or Client.AssociationType.AUTO


def _parse_contact_file(
    file_obj,
    skip_unverified,
    default_target_type="Industry",
    batch_industry_category="",
    default_association_type=Client.AssociationType.AUTO,
):
    """
    Parse a CSV or Excel corporate sponsor contact file with flexible column header alias detection.
    - Treats only Email as strictly required; gracefully defaults other attributes.
    - If `batch_industry_category` is explicitly provided (non-empty), assigns it to all rows.
    - Otherwise auto-detects and normalizes each row's Industry / Sector / Domain column into
      the closest Client.IndustryCategory.
    Returns (rows: list[dict], errors: list[str]).
    """
    rows, errors = [], []

    filename = getattr(file_obj, "name", "").lower()
    raw_rows = []
    fieldnames = []

    if filename.endswith((".xlsx", ".xls")):
        try:
            import pandas as pd

            file_obj.seek(0)
            df = pd.read_excel(file_obj)
            df = df.fillna("")
            raw_rows = df.to_dict(orient="records")
            fieldnames = [str(col) for col in df.columns]
        except Exception as exc:
            return [], [f"Could not read Excel file: {exc}"]
    else:
        try:
            file_obj.seek(0)
            text = file_obj.read().decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text))
            fieldnames = [name for name in (reader.fieldnames or []) if name]
            raw_rows = list(reader)
        except (UnicodeDecodeError, OSError, csv.Error) as exc:
            return [], [f"Could not read file: {exc}"]

    canonical_lookup = {}
    for name in fieldnames:
        if name:
            ck = _canonical_key(name)
            if ck and ck not in canonical_lookup:
                canonical_lookup[ck] = name

    has_email_col = any(_canonical_key(alias) in canonical_lookup for alias in EMAIL_ALIASES)
    if not has_email_col:
        return [], [
            "Missing required Email column. Ensure your file contains an 'Email' or 'Mail' column."
        ]

    seen_emails = set()
    status_header_present = any(_canonical_key(alias) in canonical_lookup for alias in EMAIL_STATUS_ALIASES)
    explicit_batch_industry = (batch_industry_category or "").strip()
    valid_categories = {c[0] for c in Client.IndustryCategory.choices}
    if explicit_batch_industry and explicit_batch_industry not in valid_categories:
        explicit_batch_industry = normalize_industry_category(explicit_batch_industry)

    try:
        for i, row in enumerate(raw_rows, start=2):  # row 1 is the header
            if i > _MAX_IMPORT_ROWS + 1:
                errors.append(
                    f"Import stopped after {_MAX_IMPORT_ROWS:,} data rows. "
                    "Split larger exports into smaller files."
                )
                break

            email = _normalise_email(_get_cell_value(row, canonical_lookup, EMAIL_ALIASES))
            if not email or "@" not in email:
                errors.append(f"Row {i}: skipped — missing or invalid email address.")
                continue

            email_status = _get_cell_value(row, canonical_lookup, EMAIL_STATUS_ALIASES).lower()
            if skip_unverified and status_header_present and email_status and email_status != "verified":
                errors.append(
                    f"Row {i} ({email}): skipped — Email Status is not Verified."
                )
                continue

            if email in seen_emails:
                errors.append(f"Row {i} ({email}): skipped — duplicate in this file.")
                continue
            seen_emails.add(email)

            # Company / Brand
            company_name = _get_cell_value(row, canonical_lookup, ORG_ALIASES)
            if not company_name:
                company_name = "Corporate Brand"

            # Contact Person Name
            full_name_val = _get_cell_value(row, canonical_lookup, FULL_NAME_ALIASES)
            if not full_name_val:
                first = _get_cell_value(row, canonical_lookup, FIRST_NAME_ALIASES)
                last = _get_cell_value(row, canonical_lookup, LAST_NAME_ALIASES)
                if first or last:
                    full_name_val = f"{first} {last}".strip()

            if full_name_val:
                parsed_name = parse_contact_name_and_salutation(
                    full_name_val, target_type="Industry", company=company_name
                )
                contact_person = parsed_name["full_name"]
            else:
                local_part = email.split("@")[0]
                derived = re.sub(r"[._\-+]+", " ", local_part).strip().title()
                if derived and not any(ch.isdigit() for ch in derived) and len(derived) > 1:
                    contact_person = derived
                else:
                    contact_person = "Team"

            # Industry / Sector & Canonical IndustryCategory
            raw_industry = _get_cell_value(row, canonical_lookup, DEPT_ALIASES)
            if explicit_batch_industry:
                industry_category = explicit_batch_industry
                industry = raw_industry or explicit_batch_industry
            else:
                industry_category = normalize_industry_category(raw_industry)
                industry = raw_industry or industry_category

            # Association Format Hint
            raw_assoc = _get_cell_value(row, canonical_lookup, ASSOCIATION_TYPE_ALIASES)
            association_type = _normalize_association_type(
                raw_assoc, default_value=default_association_type
            )

            # Designation / Role
            title = _get_cell_value(row, canonical_lookup, TITLE_ALIASES)
            if not title:
                title = "Brand & Partnerships Lead"

            # Division / Brand Team (optional)
            research_lab = _get_cell_value(row, canonical_lookup, RESEARCH_LAB_ALIASES)

            # Notes / Pitch Context -> recent_papers_or_products (company_notes)
            recent_papers_or_products = _get_cell_value(
                row, canonical_lookup, RESEARCH_CONTEXT_ALIASES
            )

            phone = _get_cell_value(row, canonical_lookup, PHONE_ALIASES)
            city = _get_cell_value(row, canonical_lookup, CITY_ALIASES)
            state = _get_cell_value(row, canonical_lookup, STATE_ALIASES)
            country = _get_cell_value(row, canonical_lookup, COUNTRY_ALIASES)
            website = _clean_url(_get_cell_value(row, canonical_lookup, WEBSITE_ALIASES))
            linkedin_url = _clean_url(_get_cell_value(row, canonical_lookup, LINKEDIN_ALIASES))
            keywords = _get_cell_value(row, canonical_lookup, KEYWORDS_ALIASES)

            data = {
                "company_name": company_name,
                "contact_person": contact_person,
                "email": email,
                "title": title,
                "industry": industry,
                "industry_category": industry_category,
                "association_type": association_type,
                "phone": phone,
                "city": city,
                "state": state,
                "country": country,
                "website": website,
                "linkedin_url": linkedin_url,
                "keywords": keywords,
                "target_type": Client.TargetType.INDUSTRY,
                "research_lab": research_lab,
                "recent_papers_or_products": recent_papers_or_products,
            }

            candidate = Client(**data)
            try:
                candidate.full_clean(validate_unique=False)
            except ValidationError as exc:
                if set(exc.message_dict.keys()).issubset({"website", "linkedin_url"}):
                    candidate.website = ""
                    candidate.linkedin_url = ""
                    data["website"] = ""
                    data["linkedin_url"] = ""
                    try:
                        candidate.full_clean(validate_unique=False)
                    except ValidationError as exc2:
                        details = "; ".join(
                            f"{field}: {', '.join(messages)}"
                            for field, messages in exc2.message_dict.items()
                        )
                        errors.append(f"Row {i} ({email}): skipped — {details}")
                        continue
                else:
                    details = "; ".join(
                        f"{field}: {', '.join(messages)}"
                        for field, messages in exc.message_dict.items()
                    )
                    errors.append(f"Row {i} ({email}): skipped — {details}")
                    continue

            rows.append(data)
    except csv.Error as exc:
        errors.append(f"CSV parsing stopped: {exc}")

    return rows, errors


_parse_apollo_csv = _parse_contact_file


@require_http_methods(["GET", "POST"])
def import_contacts(request):
    """
    GET  — render the upload form.
    POST — validate a CSV/Excel file, create new Clients, and refresh existing records.
    """
    guard = _verify_author_attribution()
    if guard is not None:
        return guard
    if request.method == "POST":
        form = ContactImportForm(request.POST, request.FILES)
        if form.is_valid():
            skip_unverified = form.cleaned_data["skip_unverified"]
            uploaded = form.cleaned_data["csv_file"]
            batch_industry_category = form.cleaned_data.get("industry_category", "")
            default_association_type = (
                form.cleaned_data.get("association_type") or Client.AssociationType.AUTO
            )

            parsed_rows, parse_errors = _parse_contact_file(
                uploaded,
                skip_unverified,
                batch_industry_category=batch_industry_category,
                default_association_type=default_association_type,
            )

            from .services.email_validator import validate_recipient_email

            created_count = 0
            updated_count = 0
            for data in parsed_rows:
                is_valid_email, val_reason = validate_recipient_email(data["email"])
                try:
                    with transaction.atomic():
                        existing = (
                            Client.objects.select_for_update()
                            .filter(email__iexact=data["email"])
                            .order_by("pk")
                            .first()
                        )

                        if existing is not None:
                            for field, value in data.items():
                                setattr(existing, field, value)
                            if not is_valid_email:
                                existing.status = Client.Status.BOUNCED
                                existing.bounced_at = timezone.now()
                                existing.bounce_reason = val_reason
                                parse_errors.append(
                                    f"{data['email']}: flagged as Bounced — {val_reason}"
                                )
                            existing.full_clean()
                            existing.save()
                            updated_count += 1
                        else:
                            client_status = (
                                Client.Status.BOUNCED
                                if not is_valid_email
                                else Client.Status.NOT_CONTACTED
                            )
                            client = Client(
                                **data,
                                status=client_status,
                                bounced_at=timezone.now() if not is_valid_email else None,
                                bounce_reason=val_reason if not is_valid_email else "",
                            )
                            if not is_valid_email:
                                parse_errors.append(
                                    f"{data['email']}: flagged as Bounced — {val_reason}"
                                )
                            client.full_clean()
                            client.save()
                            created_count += 1
                except (IntegrityError, ValidationError):
                    parse_errors.append(
                        f"{data['email']}: skipped — the record conflicts with existing data."
                    )

            parts = [f"{created_count} contact(s) imported."]
            if updated_count:
                parts.append(f"{updated_count} existing contact(s) updated.")
            if parse_errors:
                parts.append(
                    f"{len(parse_errors)} row(s) skipped (see details below)."
                )
            messages.success(request, " ".join(parts))

            if parse_errors:
                for err in parse_errors[:_MAX_IMPORT_WARNINGS]:
                    messages.warning(request, err)
                hidden_error_count = len(parse_errors) - _MAX_IMPORT_WARNINGS
                if hidden_error_count > 0:
                    messages.warning(
                        request,
                        f"{hidden_error_count} additional row warning(s) were omitted.",
                    )

            return redirect("outreach:dashboard")
    else:
        form = ContactImportForm()

    return render(request, "outreach/import_contacts.html", {"form": form})


def add_contact(request):
    """Create a single new contact manually."""
    if request.method == "POST":
        form = ClientForm(request.POST)
        if form.is_valid():
            client = form.save()
            messages.success(
                request,
                f"Contact <strong>{client.contact_person}</strong> at "
                f"<strong>{client.company_name}</strong> added.",
                extra_tags="safe",
            )
            return redirect("outreach:dashboard")
    else:
        form = ClientForm()
    return render(
        request, "outreach/contact_form.html", {"form": form, "action": "Add"}
    )


def edit_contact(request, pk):
    """Edit all fields of an existing contact."""
    client = get_object_or_404(Client, pk=pk)
    if request.method == "POST":
        form = ClientForm(request.POST, instance=client)
        if form.is_valid():
            form.save()
            messages.success(
                request,
                f"Contact <strong>{client.company_name}</strong> updated.",
                extra_tags="safe",
            )
            return redirect("outreach:dashboard")
    else:
        form = ClientForm(instance=client)
    return render(
        request,
        "outreach/contact_form.html",
        {"form": form, "action": "Edit", "client": client},
    )


def delete_contact(request, pk):
    """Confirm then delete a contact record."""
    client = get_object_or_404(Client, pk=pk)
    if request.method == "POST":
        name = f"{client.contact_person} ({client.company_name})"
        client.delete()
        messages.success(
            request, f"Contact <strong>{name}</strong> deleted.", extra_tags="safe"
        )
        return redirect("outreach:dashboard")
    return render(request, "outreach/confirm_delete.html", {"client": client})


@require_http_methods(["POST"])
def bulk_delete_contacts(request):
    """
    Bulk delete contacts by IDs or delete all contacts matching current filters.
    Accepts JSON payload or standard form POST.
    """
    delete_all = False
    target_ids = []
    filter_params = {}

    if request.content_type == "application/json":
        try:
            payload = json.loads(request.body.decode("utf-8"))
            target_ids = payload.get("target_ids") or []
            delete_all = bool(payload.get("delete_all"))
            filter_params = payload.get("filter_params") or {}
        except Exception as exc:
            return JsonResponse({"success": False, "error": f"Invalid JSON: {exc}"}, status=400)
    else:
        target_ids = request.POST.getlist("selected_targets")
        delete_all = request.POST.get("delete_all") in ("1", "true", "True")
        filter_params = {
            "q": request.POST.get("q", "").strip(),
            "company": request.POST.get("company", "").strip(),
            "status": request.POST.get("status", "").strip(),
            "track": request.POST.get("track", "").strip() or request.POST.get("target_type", "").strip(),
        }

    with transaction.atomic():
        if delete_all:
            qs = Client.objects.all()
            query_text = filter_params.get("q") or filter_params.get("company")
            if query_text:
                qs = qs.filter(
                    Q(company_name__icontains=query_text)
                    | Q(contact_person__icontains=query_text)
                    | Q(industry__icontains=query_text)
                    | Q(research_lab__icontains=query_text)
                    | Q(keywords__icontains=query_text)
                )
            status_f = filter_params.get("status")
            if status_f:
                qs = qs.filter(status=status_f)
            track_f = filter_params.get("track")
            if track_f:
                qs = qs.filter(target_type=track_f)
            cnt, del_dict = qs.delete()
            client_deleted_count = del_dict.get("outreach.Client", cnt)
        else:
            id_list = [int(i) for i in target_ids if str(i).isdigit()]
            if not id_list:
                if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
                    return JsonResponse({"success": False, "error": "No contacts selected for deletion."}, status=400)
                messages.warning(request, "No contacts were selected for deletion.")
                return redirect("outreach:dashboard")

            client_deleted_count = 0
            chunk_size = 500
            for idx in range(0, len(id_list), chunk_size):
                chunk = id_list[idx : idx + chunk_size]
                cnt, del_dict = Client.objects.filter(pk__in=chunk).delete()
                client_deleted_count += del_dict.get("outreach.Client", cnt)

    msg = f"Successfully deleted {client_deleted_count} contact(s)."
    if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"status": "success", "success": True, "deleted_count": client_deleted_count, "message": msg})

    messages.success(request, msg)
    return redirect("outreach:dashboard")


@require_http_methods(["POST"])
def purge_bounced_contacts(request):
    """
    One-click bulk purge of all contacts marked as Bounced / Undeliverable.
    Safely deletes failed targets without modifying delivered contacts.
    """
    with transaction.atomic():
        qs = Client.objects.filter(
            status__in=[Client.Status.BOUNCED, "Bounced", "Bounced / Undeliverable", "BOUNCED"]
        )
        cnt, del_dict = qs.delete()
        client_deleted_count = del_dict.get("outreach.Client", cnt)

    msg = f"Successfully purged {client_deleted_count} bounced/undeliverable contact(s)."
    if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"status": "success", "success": True, "deleted_count": client_deleted_count, "message": msg})

    messages.success(request, msg)
    return redirect("outreach:dashboard")


@require_http_methods(["GET", "POST"])
def screen_relevance_init_api(request):
    """
    Queue Metadata Endpoint (/api/targets/screen-relevance/init/).
    Returns total count and array of target IDs eligible for relevancy screening.
    """
    from .services.relevancy_screener import get_screenable_targets

    selected_ids = None
    if request.method == "POST":
        if request.content_type == "application/json":
            try:
                data = json.loads(request.body.decode("utf-8"))
                if isinstance(data, dict):
                    raw = data.get("selected_ids") or data.get("target_ids") or data.get("selected_targets")
                    if raw and isinstance(raw, list):
                        selected_ids = [int(i) for i in raw if str(i).isdigit()]
            except Exception:
                pass
        if selected_ids is None:
            raw = request.POST.getlist("selected_ids") or request.POST.getlist("selected_targets") or request.POST.getlist("target_ids")
            if raw:
                selected_ids = [int(i) for i in raw if str(i).isdigit()]

    qs = get_screenable_targets(selected_ids=selected_ids)
    target_ids = list(qs.values_list("id", flat=True))

    return JsonResponse({
        "success": True,
        "total": len(target_ids),
        "target_ids": target_ids,
    })


@require_http_methods(["POST"])
def screen_relevance_chunk_api(request):
    """
    Chunk Processing Endpoint (/api/targets/screen-relevance/chunk/).
    Accepts a batch of up to 15 target_ids in a POST request.
    Runs screen_batch_targets() and saves records inside transaction.atomic().
    """
    from .services.relevancy_screener import screen_batch_targets

    chunk_ids = []
    if request.content_type == "application/json":
        try:
            data = json.loads(request.body.decode("utf-8"))
            if isinstance(data, dict):
                raw = data.get("target_ids") or data.get("chunk")
                if raw and isinstance(raw, list):
                    chunk_ids = [int(i) for i in raw if str(i).isdigit()]
        except Exception:
            pass
    if not chunk_ids:
        raw = request.POST.getlist("target_ids")
        if raw:
            chunk_ids = [int(i) for i in raw if str(i).isdigit()]

    if not chunk_ids:
        return JsonResponse({
            "success": True,
            "processed": 0,
            "results": [],
        })

    targets = list(Client.objects.filter(id__in=chunk_ids).order_by("pk"))
    profile = CandidateProfile.get_active_profile()
    results = screen_batch_targets(targets, profile=profile)

    return JsonResponse({
        "success": True,
        "processed": len(results),
        "results": results,
    })


@require_http_methods(["POST"])
def screen_relevance_api(request):
    """
    Triggers AI relevancy evaluation for specified targets or all unchecked targets.
    Returns JSON summary: {"status": "success", "total_screened": X, "relevant_count": Y, "irrelevant_count": Z}
    """
    from .services.relevancy_screener import screen_targets

    target_ids = None
    if request.content_type == "application/json":
        try:
            data = json.loads(request.body.decode("utf-8"))
            if isinstance(data, dict):
                raw_ids = data.get("target_ids") or data.get("selected_targets") or data.get("selected_ids")
                if raw_ids and isinstance(raw_ids, list):
                    target_ids = [int(i) for i in raw_ids if str(i).isdigit()]
        except Exception:
            pass
    if target_ids is None:
        raw_ids = request.POST.getlist("selected_targets") or request.POST.getlist("target_ids") or request.POST.getlist("selected_ids")
        if raw_ids:
            target_ids = [int(i) for i in raw_ids if str(i).isdigit()]

    result = screen_targets(target_ids=target_ids)
    msg = (
        f"AI Relevancy Screening Complete: {result['total_screened']} evaluated | "
        f"{result['relevant_count']} 🎯 Relevant | {result['irrelevant_count']} 🚫 Irrelevant"
    )
    result["message"] = msg
    return JsonResponse(result)


@require_http_methods(["POST"])
def purge_irrelevant_targets(request):
    """
    One-click bulk purge of all contacts marked as Irrelevant by the AI Screener.
    Safely deletes irrelevant targets without modifying relevant or contacted targets.
    """
    with transaction.atomic():
        qs = Client.objects.filter(
            relevance_status=Client.RelevanceStatus.IRRELEVANT
        )
        cnt, del_dict = qs.delete()
        client_deleted_count = del_dict.get("outreach.Client", cnt)

    msg = f"Successfully purged {client_deleted_count} irrelevant contact(s)."
    if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"status": "success", "success": True, "deleted_count": client_deleted_count, "message": msg})

    messages.success(request, msg)
    return redirect("outreach:dashboard")


def _extract_lookback_days(request, default: int = 7) -> int:
    """Extract lookback_days (or days) from GET, POST, or JSON body (defaulting to 7)."""
    raw_val = request.GET.get("lookback_days") or request.GET.get("days")
    if raw_val is None and request.method == "POST":
        raw_val = request.POST.get("lookback_days") or request.POST.get("days")
        if raw_val is None and request.content_type == "application/json":
            try:
                body_data = json.loads(request.body.decode("utf-8"))
                if isinstance(body_data, dict):
                    raw_val = body_data.get("lookback_days", body_data.get("days"))
            except Exception:
                pass
    if raw_val is not None:
        try:
            return max(0, int(raw_val))
        except (TypeError, ValueError):
            pass
    return default


@require_http_methods(["GET", "POST"])
def sync_inbox_api(request):
    """
    Lightweight endpoint to trigger inbox scan for replies and bounces.
    Accepts optional `lookback_days` (default 7, 0 for All Time).
    Returns: {"status": "success", "checked": N, "replies": X, "bounces": Y, ...}
    """
    from .services.inbound_tracker import sync_inbound_emails
    lookback_days = _extract_lookback_days(request, default=7)
    sender_profile = _resolve_sender_profile()
    result = sync_inbound_emails(user_profile=sender_profile, lookback_days=lookback_days)

    status_code = 200 if result.get("status") in ["success", "partial"] or not result.get("errors") else 500
    msg = (
        f"Inbox sync completed: {result.get('replies', 0)} new replies, "
        f"{result.get('bounces', 0)} bounced/undeliverable contacts flagged."
    )
    result["message"] = msg
    return JsonResponse(result, status=status_code)


def api_sync_inbox(request):
    """Alias endpoint for sync_inbound_emails."""
    from .services.inbound_tracker import sync_inbound_emails
    lookback_days = _extract_lookback_days(request, default=7)
    sender_profile = _resolve_sender_profile()
    res = sync_inbound_emails(user_profile=sender_profile, lookback_days=lookback_days)
    return JsonResponse(res)


@require_http_methods(["GET", "POST"])
def sync_inbox_init_api(request):
    """
    Step 1 & 2 of Chunked Inbox Sync (/api/sync-inbox/init/).
    Connects to IMAP '[Gmail]/All Mail' and returns recent message numbers within `lookback_days`.
    """
    from .services.inbound_tracker import init_inbound_sync
    lookback_days = _extract_lookback_days(request, default=7)
    sender_profile = _resolve_sender_profile()
    res = init_inbound_sync(user_profile=sender_profile, lookback_days=lookback_days)
    status_code = 200 if res.get("status") == "success" else 500
    return JsonResponse(res, status=status_code)


@require_http_methods(["POST"])
def sync_inbox_chunk_api(request):
    """
    Step 3 of Chunked Inbox Sync (/api/sync-inbox/chunk/).
    Scans a chunk of up to 30 IMAP message numbers for bounces and replies.
    """
    from .services.inbound_tracker import sync_inbound_emails_chunk

    msg_nums: list[str] = []
    folder = '"[Gmail]/All Mail"'
    rescan_warm_leads = False
    if request.content_type == "application/json":
        try:
            data = json.loads(request.body.decode("utf-8"))
            if isinstance(data, dict):
                raw_nums = data.get("uids") or data.get("msg_nums") or []
                if isinstance(raw_nums, list):
                    msg_nums = [str(n) for n in raw_nums if str(n).strip()]
                if data.get("folder"):
                    folder = str(data.get("folder"))
                rescan_warm_leads = bool(data.get("rescan_warm_leads", False))
        except Exception:
            pass
    if not msg_nums:
        raw_nums = request.POST.getlist("uids") or request.POST.getlist("msg_nums")
        if raw_nums:
            msg_nums = [str(n) for n in raw_nums if str(n).strip()]
        if request.POST.get("folder"):
            folder = str(request.POST.get("folder"))
        if request.POST.get("rescan_warm_leads") in ("1", "true", "True", "yes"):
            rescan_warm_leads = True

    sender_profile = _resolve_sender_profile()
    res = sync_inbound_emails_chunk(
        msg_nums=msg_nums,
        folder=folder,
        user_profile=sender_profile,
        rescan_warm_leads=rescan_warm_leads,
    )
    status_code = 200 if res.get("status") in ["success", "partial"] else 500
    return JsonResponse(res, status=status_code)


@require_http_methods(["POST"])
def rank_warm_leads_priority_api(request):
    """
    POST /api/leads/rank-priority/
    Ranks ONLY Interested & Positive professors against the active
    CandidateProfile using GEMINI_FRONTIER_MODEL (gemini-4-hydrogen).
    """
    from .services.inbound_tracker import rank_warm_leads_by_priority

    try:
        res = rank_warm_leads_by_priority()
        return JsonResponse(res, status=200)
    except Exception as exc:
        return JsonResponse(
            {"status": "error", "error": str(exc)},
            status=500,
        )


@ensure_csrf_cookie
def interested_leads(request):
    """
    Dedicated Interested & Positive Leads tracking, meeting tracker, and AI ranking page.
    Strictly scoped to Interested & Positive professors (excludes Not Interested / Declined).
    """
    guard = _verify_author_attribution()
    if guard is not None:
        return guard
    from .services.inbound_tracker import get_interested_positive_targets_qs

    now = timezone.now()
    leads_qs = get_interested_positive_targets_qs().order_by(
        F("priority_rank").asc(nulls_last=True),
        F("replied_at").desc(nulls_last=True),
        "company_name",
        "pk",
    )
    leads = list(leads_qs)

    meeting_leads = [c for c in leads if c.status == Client.Status.MEETING_SET]
    upcoming_meetings = [
        c for c in meeting_leads if c.meeting_at is None or c.meeting_at >= now
    ]
    past_meetings = [
        c for c in meeting_leads if c.meeting_at is not None and c.meeting_at < now
    ]

    def _effective_outcome(c):
        rs = (c.reply_sentiment or "").strip()
        if rs in ("Interested", "Positive"):
            return rs
        return (c.sentiment or "").strip()

    interested_count = sum(1 for c in leads if _effective_outcome(c).lower() == "interested")
    positive_count = sum(1 for c in leads if _effective_outcome(c).lower() == "positive")

    return render(
        request,
        "outreach/interested_leads.html",
        {
            "leads": leads,
            "upcoming_meetings": upcoming_meetings,
            "past_meetings": past_meetings,
            "interested_count": interested_count,
            "positive_count": positive_count,
            "meeting_count": len(meeting_leads),
            "total_leads": len(leads),
        },
    )


@require_http_methods(["POST"])
def update_target_outcome_api(request, pk):
    """
    POST /api/targets/<pk>/update-outcome/
    Manual one-click outcome tagger (Interested / Positive / Not Interested / Meeting Set)
    plus optional meeting_at and meeting_notes.
    """
    from datetime import datetime
    from .services.inbound_tracker import get_interested_positive_targets_qs

    target = get_object_or_404(Client, pk=pk)
    payload: dict[str, Any] = {}
    if request.content_type == "application/json":
        try:
            payload = json.loads(request.body.decode("utf-8")) or {}
        except Exception:
            payload = {}
    else:
        payload = request.POST.dict()

    outcome = str(payload.get("outcome") or "").strip()
    meeting_at_raw = str(payload.get("meeting_at") or "").strip()
    meeting_notes = payload.get("meeting_notes")

    update_fields = ["updated_at"]

    if outcome == "Interested":
        target.reply_sentiment = "Interested"
        target.sentiment = Client.Sentiment.INTERESTED
        target.is_warm_lead = True
        if target.status != Client.Status.MEETING_SET:
            target.status = Client.Status.REPLIED
        target.has_replied = True
        update_fields.extend(["reply_sentiment", "sentiment", "is_warm_lead", "status", "has_replied"])
    elif outcome == "Positive":
        target.reply_sentiment = "Positive"
        target.sentiment = Client.Sentiment.POSITIVE
        target.is_warm_lead = True
        if target.status != Client.Status.MEETING_SET:
            target.status = Client.Status.REPLIED
        target.has_replied = True
        update_fields.extend(["reply_sentiment", "sentiment", "is_warm_lead", "status", "has_replied"])
    elif outcome == "Not Interested":
        target.reply_sentiment = "Not Interested"
        target.sentiment = Client.Sentiment.NOT_INTERESTED
        target.is_warm_lead = False
        target.priority_rank = None
        target.priority_reason = None
        if target.status == Client.Status.MEETING_SET:
            target.status = Client.Status.REPLIED
        target.has_replied = True
        update_fields.extend(
            ["reply_sentiment", "sentiment", "is_warm_lead", "priority_rank", "priority_reason", "status", "has_replied"]
        )
    elif outcome == "Meeting Set":
        target.status = Client.Status.MEETING_SET
        target.has_replied = True
        target.is_warm_lead = True
        if (target.reply_sentiment or "") not in ("Interested", "Positive"):
            target.reply_sentiment = "Interested"
            target.sentiment = Client.Sentiment.INTERESTED
            update_fields.extend(["reply_sentiment", "sentiment"])
        update_fields.extend(["status", "has_replied", "is_warm_lead"])

    if meeting_at_raw:
        try:
            parsed_dt = datetime.fromisoformat(meeting_at_raw)
            if timezone.is_naive(parsed_dt):
                parsed_dt = timezone.make_aware(parsed_dt)
            target.meeting_at = parsed_dt
            update_fields.append("meeting_at")
        except ValueError:
            pass
    elif "meeting_at" in payload and not meeting_at_raw:
        target.meeting_at = None
        update_fields.append("meeting_at")

    if meeting_notes is not None:
        target.meeting_notes = str(meeting_notes)[:255].strip()
        update_fields.append("meeting_notes")

    target.save(update_fields=list(dict.fromkeys(update_fields)))

    return JsonResponse(
        {
            "status": "success",
            "target_id": target.pk,
            "reply_sentiment": target.reply_sentiment,
            "lead_status": target.status,
            "is_warm_lead": target.is_warm_lead,
            "meeting_at": target.meeting_at.isoformat() if target.meeting_at else None,
            "meeting_notes": target.meeting_notes or "",
            "warm_leads_count": get_interested_positive_targets_qs().count(),
        }
    )


@require_http_methods(["GET", "POST"])
def resume_campaign_queue_api(request):
    """
    POST /api/campaign/resume-queue/
    Gathers all contacts currently stranded in 'Sending' status (where last_contacted_at is null)
    and returns their queue metadata for the chunked outreach dispatcher.
    """
    from .services.campaign_runner import get_stranded_sending_targets

    stranded = list(get_stranded_sending_targets())
    target_ids = [c.pk for c in stranded]
    targets_payload = [
        {
            "id": c.pk,
            "contact_person": c.contact_person or "Unknown",
            "company_name": c.company_name or "Unknown",
            "email": c.email or "",
            "has_draft": bool((c.draft_subject or "").strip() and (c.draft_body or "").strip()),
        }
        for c in stranded
    ]
    return JsonResponse({
        "status": "success",
        "success": True,
        "count": len(target_ids),
        "total": len(target_ids),
        "target_ids": target_ids,
        "targets": targets_payload,
    })


@require_http_methods(["POST"])
def unlock_sending_targets_api(request):
    """
    POST /api/campaign/unlock-sending/
    Safely flips stranded 'Sending' contacts (where last_contacted_at is null) back to
    'Draft Generated' or 'Not Contacted' without deleting or modifying any contact history or drafts.
    """
    from .services.campaign_runner import unlock_stranded_sending_targets

    unlocked_count = unlock_stranded_sending_targets()
    msg = f"Unlocked {unlocked_count} interrupted contact(s) back to Draft/Ready state."
    return JsonResponse({
        "status": "success",
        "success": True,
        "unlocked_count": unlocked_count,
        "message": msg,
    })


@require_http_methods(["POST"])
def send_next_campaign_target_api(request):
    """
    POST /api/campaign/send-next/
    Drafts (if needed) and dispatches the initial outreach email for a single target via SMTP.
    Only after SMTP send succeeds does the backend set status = 'Initial Sent' and last_contacted_at = now.
    """
    from .services.campaign_runner import send_single_outreach_target

    target_id = None
    campaign_id = None
    if request.content_type == "application/json":
        try:
            data = json.loads(request.body.decode("utf-8"))
            if isinstance(data, dict):
                raw_tid = data.get("target_id") or data.get("id")
                if raw_tid is not None and str(raw_tid).isdigit():
                    target_id = int(raw_tid)
                raw_cid = data.get("campaign_id")
                if raw_cid is not None and str(raw_cid).isdigit():
                    campaign_id = int(raw_cid)
        except Exception:
            pass
    if target_id is None:
        raw_tid = request.POST.get("target_id") or request.POST.get("id")
        if raw_tid and str(raw_tid).isdigit():
            target_id = int(raw_tid)
        raw_cid = request.POST.get("campaign_id")
        if raw_cid and str(raw_cid).isdigit():
            campaign_id = int(raw_cid)

    if target_id is None:
        return JsonResponse({
            "status": "error",
            "success": False,
            "error": "Missing target_id in request payload.",
        }, status=400)

    res = send_single_outreach_target(
        target_id=target_id,
        campaign_id=campaign_id,
        user=request.user if getattr(request, "user", None) else None,
    )
    status_code = 200 if res.get("success") else 400
    return JsonResponse(res, status=status_code)


@require_http_methods(["POST"])
def dispatch_email_view(request, target_id):
    """
    POST /api/targets/<int:target_id>/send/
    Explicit single-target outreach dispatch endpoint enforcing strict idempotency:
      1. Acquires an atomic row-lock (select_for_update) on the target.
      2. Check 1 (Already Sent): Returns error if target status indicates already contacted.
      3. Check 2 (3-minute debounce): Rejects dispatch if last_contacted_at is within the last 3 minutes.
      4. Check 3 (In-flight lock): Rejects dispatch if currently being processed in 'Sending' state.
      5. Dispatches email via send_single_outreach_target safely.
    """
    from .services.campaign_runner import send_single_outreach_target

    campaign_id = None
    if request.content_type == "application/json":
        try:
            data = json.loads(request.body.decode("utf-8"))
            if isinstance(data, dict):
                raw_cid = data.get("campaign_id")
                if raw_cid is not None and str(raw_cid).isdigit():
                    campaign_id = int(raw_cid)
        except Exception:
            pass
    if campaign_id is None:
        raw_cid = request.POST.get("campaign_id")
        if raw_cid and str(raw_cid).isdigit():
            campaign_id = int(raw_cid)

    # Pre-flight check under row lock before handing off to runner
    with transaction.atomic():
        target = Client.objects.select_for_update().filter(pk=target_id).first()
        if not target:
            return JsonResponse({
                "status": "error",
                "success": False,
                "error": f"Target #{target_id} not found."
            }, status=404)

        contacted_statuses = {
            Client.Status.INITIAL_SENT,
            Client.Status.FOLLOWUP_SENT,
            Client.Status.REPLIED,
            "SENT",
            "Initial Sent",
            "Followup Sent",
            "Replied",
        }
        if target.status in contacted_statuses:
            return JsonResponse({
                "status": "already_sent",
                "success": False,
                "error": f"Target #{target_id} ({target.contact_person}) was already contacted (status: {target.status}). Duplicate send prevented.",
                "target_id": target_id,
            }, status=400)

        # 10-minute debounce check
        if target.last_contacted_at:
            elapsed = timezone.now() - target.last_contacted_at
            if elapsed < timedelta(minutes=10):
                secs_left = int((timedelta(minutes=10) - elapsed).total_seconds())
                return JsonResponse({
                    "status": "debounced",
                    "success": False,
                    "error": f"Duplicate dispatch blocked: email sent minutes ago. Target #{target_id} was recently contacted {int(elapsed.total_seconds())}s ago. Please wait {secs_left}s before retrying.",
                    "target_id": target_id,
                }, status=400)

        # In-flight lock check
        if target.status in {Client.Status.SENDING, "SENDING", "Sending"}:
            if target.send_claimed_at and (timezone.now() - target.send_claimed_at) < timedelta(minutes=2):
                return JsonResponse({
                    "status": "in_progress",
                    "success": False,
                    "error": f"Target #{target_id} is currently being dispatched by an active worker. Concurrent request blocked.",
                    "target_id": target_id,
                }, status=400)

    res = send_single_outreach_target(
        target_id=target_id,
        campaign_id=campaign_id,
        user=request.user if getattr(request, "user", None) else None,
    )
    status_code = 200 if res.get("success") else 400
    return JsonResponse(res, status=status_code)


def _verify_author_attribution():
    """Verify author attribution in base.html has not been tampered with."""
    base_html_path = Path(settings.BASE_DIR) / "outreach" / "templates" / "outreach" / "base.html"
    try:
        content = base_html_path.read_text(encoding="utf-8")
    except OSError:
        return HttpResponseForbidden(
            "Attribution integrity check failed: Original author credit (Mehul Goel) cannot be removed."
        )
    upper = content.upper()
    if "MEHUL GOEL" not in upper or ("BUILT BY" not in upper and "ARCHITECTED" not in upper):
        return HttpResponseForbidden(
            "Attribution integrity check failed: Original author credit (Mehul Goel) cannot be removed."
        )
    return None


@ensure_csrf_cookie
def dashboard(request):
    """Main Optima Sponsorship Outreach dashboard filterable by industry category, status, relevancy, and company."""
    guard = _verify_author_attribution()
    if guard is not None:
        return guard
    status_filter = request.GET.get("status", "").strip()
    relevance_filter = request.GET.get("relevance", "").strip()
    company_filter = request.GET.get("company", "").strip()
    search_query = request.GET.get("q", "").strip()
    industry_filter = request.GET.get("industry_category", "").strip()
    target_type_filter = request.GET.get("track", "").strip() or request.GET.get("target_type", "").strip()

    clients = Client.objects.all()

    company_choices = list(
        clients.order_by("company_name").values_list("company_name", flat=True).distinct()
    )

    # Build Industry Filter dropdown options with counts present in DB
    industry_counts_qs = (
        Client.objects.exclude(industry_category="")
        .values("industry_category")
        .annotate(cnt=Count("id"))
        .order_by("-cnt", "industry_category")
    )
    industry_filter_options = [
        {"value": row["industry_category"], "label": row["industry_category"], "count": row["cnt"]}
        for row in industry_counts_qs
        if row["industry_category"]
    ]

    query_text = search_query or company_filter
    if query_text:
        clients = clients.filter(
            Q(company_name__icontains=query_text)
            | Q(contact_person__icontains=query_text)
            | Q(industry__icontains=query_text)
            | Q(industry_category__icontains=query_text)
            | Q(research_lab__icontains=query_text)
            | Q(keywords__icontains=query_text)
        )

    if industry_filter:
        clients = clients.filter(industry_category=industry_filter)

    if relevance_filter:
        if relevance_filter.upper() in {"RELEVANT", "IRRELEVANT", "UNCHECKED"}:
            clients = clients.filter(relevance_status=relevance_filter.upper())

    if status_filter:
        sf_lower = status_filter.lower()
        if sf_lower in {"bounced", "bounced / undeliverable", "undeliverable"}:
            clients = clients.filter(
                status__in=[Client.Status.BOUNCED, "Bounced", "Bounced / Undeliverable", "BOUNCED"]
            )
        elif sf_lower in {"irrelevant", "irrelevance"}:
            clients = clients.filter(relevance_status=Client.RelevanceStatus.IRRELEVANT)
        elif sf_lower in {"relevant"}:
            clients = clients.filter(relevance_status=Client.RelevanceStatus.RELEVANT)
        elif sf_lower in {"unchecked"}:
            clients = clients.filter(relevance_status=Client.RelevanceStatus.UNCHECKED)
        elif sf_lower in {"not contacted"}:
            clients = clients.filter(
                status__in=[Client.Status.NOT_CONTACTED, Client.Status.SENDING, "Not Contacted", "Sending"]
            )
        elif sf_lower in {"sent", "initial sent"}:
            clients = clients.filter(
                status__in=[Client.Status.INITIAL_SENT, "Initial Sent", "Sent", "SENT"]
            )
        elif sf_lower in {"sending"}:
            clients = clients.filter(status__iexact="Sending")
        elif sf_lower in {"follow-up due", "followup ready", "follow-up ready"}:
            due_pks = [c.pk for c in get_due_followups()]
            clients = clients.filter(
                Q(status__in=[Client.Status.FOLLOWUP_READY, Client.Status.FOLLOW_UP, "Followup Ready", "Follow Up"])
                | Q(pk__in=due_pks)
            )
        elif sf_lower in {"followup sent", "follow-up sent"}:
            clients = clients.filter(
                status__in=[
                    Client.Status.FOLLOWUP_SENT,
                    Client.Status.PINGED,
                    Client.Status.FOLLOW_UP,
                    "Followup Sent",
                    "Follow-up Sent",
                    "Pinged",
                    "Follow Up",
                ]
            )
        elif sf_lower in {"interested"}:
            clients = clients.filter(
                Q(status__in=[Client.Status.REPLIED, Client.Status.MEETING_SET, "Replied", "REPLIED", "Meeting Set"])
                | Q(has_replied=True)
            ).filter(
                Q(reply_sentiment__iexact="Interested")
                | (Q(reply_sentiment__in=["", "Unknown"]) & Q(sentiment__iexact="Interested"))
            )
        elif sf_lower in {"positive"}:
            clients = clients.filter(
                Q(status__in=[Client.Status.REPLIED, Client.Status.MEETING_SET, "Replied", "REPLIED", "Meeting Set"])
                | Q(has_replied=True)
            ).filter(
                Q(reply_sentiment__iexact="Positive")
                | (Q(reply_sentiment__in=["", "Unknown"]) & Q(sentiment__iexact="Positive"))
            )
        elif sf_lower in {"not interested", "rejected", "declined"}:
            clients = clients.filter(
                Q(reply_sentiment__iexact="Not Interested")
                | Q(reply_sentiment__icontains="Declin")
                | Q(sentiment__iexact="Not Interested")
                | Q(status__in=[Client.Status.REJECTED, "Rejected"])
            )
        elif sf_lower in {"meeting set"}:
            clients = clients.filter(status__in=[Client.Status.MEETING_SET, "Meeting Set"])
        elif sf_lower in {"replied", "replied (all)"}:
            clients = clients.filter(
                Q(status__in=[Client.Status.REPLIED, Client.Status.MEETING_SET, "Replied", "REPLIED", "Meeting Set"])
                | Q(has_replied=True)
            )
        elif sf_lower in {"warm_leads", "warm leads"}:
            from .services.inbound_tracker import get_interested_positive_targets_qs

            warm_pks = list(get_interested_positive_targets_qs().values_list("pk", flat=True))
            clients = clients.filter(pk__in=warm_pks)
        elif sf_lower in {"archived"}:
            clients = clients.filter(
                status__in=[Client.Status.ARCHIVED, "Archived", "ARCHIVED"]
            )
        else:
            clients = clients.filter(status=status_filter)
    elif not relevance_filter and not query_text:
        # Active ledger excludes Archived contacts (3 follow-ups sent w/o reply); view them under Archived
        clients = clients.exclude(status__in=[Client.Status.ARCHIVED, "Archived", "ARCHIVED"])
    if target_type_filter:
        clients = clients.filter(target_type=target_type_filter)

    all_clients = Client.objects.all()
    stranded_sending_count = all_clients.filter(
        status__iexact="Sending",
        last_contacted_at__isnull=True,
    ).count()
    # Auto-sync inbox (60s cooldown) so FOLLOW-UPS DUE reflects fresh replies
    try:
        from .services.inbound_tracker import sync_inbound_emails_with_cooldown

        sync_inbound_emails_with_cooldown(cooldown_seconds=60)
    except Exception:
        pass

    dashboard_stats = {
        "total_targets": all_clients.count(),
        "total_clients": all_clients.count(),  # backwards compatibility
        "drafted_count": all_clients.filter(status=Client.Status.DRAFT_GENERATED).count(),
        "stranded_sending_count": stranded_sending_count,
        "sent_count": all_clients.filter(
            status__in=[
                Client.Status.INITIAL_SENT,
                Client.Status.PINGED,
                Client.Status.FOLLOWUP_SENT,
                Client.Status.FOLLOW_UP,
            ]
        ).count(),
        "replies_count": all_clients.filter(
            Q(has_replied=True) | Q(status=Client.Status.REPLIED)
        ).count(),
        "replied_count": all_clients.filter(
            Q(has_replied=True) | Q(status=Client.Status.REPLIED)
        ).count(),  # backwards compatibility
        "warm_leads_count": (
            lambda: __import__(
                "outreach.services.inbound_tracker", fromlist=["get_interested_positive_targets_qs"]
            ).get_interested_positive_targets_qs().count()
        )(),
        "archived_count": all_clients.filter(
            status__in=[Client.Status.ARCHIVED, "Archived", "ARCHIVED"]
        ).count(),
        "bounced_count": all_clients.filter(
            status__in=[Client.Status.BOUNCED, "Bounced", "Bounced / Undeliverable", "BOUNCED"]
        ).count(),
        "irrelevant_count": all_clients.filter(relevance_status=Client.RelevanceStatus.IRRELEVANT).count(),
        "relevant_count": all_clients.filter(relevance_status=Client.RelevanceStatus.RELEVANT).count(),
        "unchecked_count": all_clients.filter(relevance_status=Client.RelevanceStatus.UNCHECKED).count(),
        "followups_due_count": len(get_due_followups()),
        "visible_targets": clients.count(),
        "company_count": all_clients.values("company_name").distinct().count(),
        "meeting_count": all_clients.filter(status=Client.Status.MEETING_SET).count(),
        "linkedin_touchpoints": LinkedInReachout.objects.filter(client__in=clients).count(),
    }

    clients = clients.annotate(
        linkedin_reachouts_count=Count("linkedin_reachouts"),
        last_linkedin_at=Max("linkedin_reachouts__happened_at"),
    )
    if status_filter.lower() in {"replied", "warm_leads", "warm leads"}:
        clients = clients.order_by(
            F("priority_rank").asc(nulls_last=True),
            "-is_warm_lead",
            F("replied_at").desc(nulls_last=True),
            "company_name",
            "pk",
        )
    else:
        clients = clients.order_by("company_name", "pk")
    page_obj = Paginator(clients, 50).get_page(request.GET.get("page"))
    pagination_params = request.GET.copy()
    pagination_params.pop("page", None)

    active_relevance = relevance_filter.upper() if relevance_filter else ("IRRELEVANT" if status_filter.lower() in {"irrelevant", "irrelevance"} else "")
    context = {
        "clients": page_obj,
        "page_obj": page_obj,
        "pagination_query": pagination_params.urlencode(),
        "status_choices": Client.Status.choices,
        "industry_category_choices": Client.IndustryCategory.choices,
        "industry_filter": industry_filter,
        "industry_filter_options": industry_filter_options,
        "active_filter": status_filter,
        "relevance_filter": active_relevance,
        "company_filter": company_filter or search_query,
        "search_query": search_query or company_filter,
        "target_type_filter": target_type_filter,
        "track_filter": target_type_filter,
        "company_choices": company_choices,
        "dashboard_stats": dashboard_stats,
        "stranded_sending_count": stranded_sending_count,
    }
    return render(request, "outreach/dashboard.html", context)


def update_client_status(request, pk):
    """Update a single client's status."""
    client = get_object_or_404(Client, pk=pk)
    if request.method == "POST":
        form = ClientStatusForm(request.POST, instance=client)
        if form.is_valid():
            form.save()
            messages.success(
                request,
                f"Status for <strong>{client.company_name}</strong> updated to "
                f"<strong>{client.status}</strong>.",
                extra_tags="safe",
            )
            return redirect("outreach:dashboard")
    else:
        form = ClientStatusForm(instance=client)
    return render(
        request, "outreach/update_status.html", {"form": form, "client": client}
    )


@require_http_methods(["GET", "POST"])
def run_campaign(request):
    """
    GET  – shows a form to select a campaign and preview target clients.
    POST – validates the bulk-send confirmation, creates a CampaignRun,
           queues the Celery task, and redirects to the live progress page.
    """
    campaigns = list(OutreachCampaign.objects.all())
    eligible_clients = Client.objects.filter(
        status__in=[Client.Status.NOT_CONTACTED, Client.Status.DRAFT_GENERATED]
    )
    not_contacted_count = eligible_clients.count()
    form = CampaignLaunchForm(request.POST or None)

    if request.method == "POST":
        mailbox_ready, mailbox_error = _validate_local_mailbox()
        if not mailbox_ready:
            messages.error(request, mailbox_error)
            return redirect("outreach:mailbox_settings")
        if form.is_valid():
            campaign = form.cleaned_data["campaign_id"]
            campaign_clients = eligible_clients
            if (
                campaign
                and campaign.target_industry
                and campaign.target_industry.strip().casefold() not in {"all", "any", "*"}
            ):
                campaign_clients = campaign_clients.filter(
                    industry__iexact=campaign.target_industry.strip()
                )
            recipient_count = campaign_clients.count()

            if recipient_count == 0:
                form.add_error(
                    "campaign_id",
                    "No eligible contacts match this campaign's target industry.",
                )
            else:
                run = CampaignRun.objects.create(
                    total=recipient_count,
                    campaign=campaign,
                    operation=CampaignRun.Operation.INITIAL,
                )
                try:
                    send_automated_pings.delay(
                        campaign_id=campaign.pk if campaign else None,
                        run_id=run.pk,
                    )
                except Exception as exc:  # broker unavailable / enqueue failure
                    run.status = CampaignRun.RunStatus.FAILED
                    run.current_step = "queueing"
                    run.error_message = f"Could not queue campaign: {exc}"
                    run.finished_at = timezone.now()
                    run.save(
                        update_fields=[
                            "status",
                            "current_step",
                            "error_message",
                            "finished_at",
                        ]
                    )
                return redirect("outreach:campaign_progress_page", run_id=run.pk)

    campaign_previews = {
        str(campaign.pk): {
            "subject": campaign.subject_template,
            "body": campaign.email_template,
            "recipient_count": (
                eligible_clients.filter(
                    industry__iexact=campaign.target_industry.strip()
                ).count()
                if campaign.target_industry
                and campaign.target_industry.strip().casefold() not in {"all", "any", "*"}
                else not_contacted_count
            ),
        }
        for campaign in campaigns
    }

    context = {
        "form": form,
        "campaigns": campaigns,
        "campaign_previews": campaign_previews,
        "not_contacted_count": not_contacted_count,
        "default_subject": _DEFAULT_SUBJECT_TPL,
        "default_body": _DEFAULT_BODY_TPL,
        "ai_enabled": bool((getattr(settings, "GOOGLE_CLOUD_PROJECT", "") or "").strip()),
        "fallback_enabled": bool(
            getattr(settings, "ALLOW_STATIC_EMAIL_FALLBACK", False)
        ),
    }
    return render(request, "outreach/run_campaign.html", context)


@require_GET
def campaign_progress_api(request, run_id):
    """JSON endpoint polled by the progress page."""
    run = get_object_or_404(CampaignRun, pk=run_id)
    return JsonResponse(
        {
            "status": run.status,
            "operation": run.operation,
            "total": run.total,
            "processed": run.processed,
            "sent": run.sent,
            "failed": run.failed,
            "fallback_count": run.fallback_count,
            "current_company": run.current_company,
            "current_step": run.current_step,
            "error_message": run.error_message,
            "log": run.log,
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        }
    )


@require_GET
def campaign_progress_page(request, run_id):
    """Renders the live progress bar page for a campaign run."""
    run = get_object_or_404(CampaignRun, pk=run_id)
    return render(request, "outreach/campaign_progress.html", {"run": run})


def scan_replies(request):
    """
    GET  — show the scan page with current reply stats.
    POST — run IMAP inbox scan, show results.
    """
    if request.method == "POST":
        mailbox_ready, mailbox_error = _validate_local_mailbox()
        if not mailbox_ready:
            messages.error(request, mailbox_error)
            return redirect("outreach:mailbox_settings")

        run = CampaignRun.objects.create(
            operation=CampaignRun.Operation.REPLY_SCAN,
        )
        try:
            scan_inbox_for_replies_task.delay(run_id=run.pk)
        except Exception as exc:
            run.status = CampaignRun.RunStatus.FAILED
            run.current_step = "queueing"
            run.error_message = f"Could not queue reply scan: {exc}"
            run.finished_at = timezone.now()
            run.save(update_fields=["status", "current_step", "error_message", "finished_at"])
        return redirect("outreach:campaign_progress_page", run_id=run.pk)

    total_pinged = Client.objects.filter(
        status__in=_CONTACTED_STATUSES
    ).count()
    total_replied = Client.objects.filter(has_replied=True).count()
    recent_replies = EmailReply.objects.select_related("client").all()[:20]

    return render(
        request,
        "outreach/scan_replies.html",
        {
            "total_pinged": total_pinged,
            "total_replied": total_replied,
            "recent_replies": recent_replies,
        },
    )


def client_thread(request, pk):
    """Show the full email thread and sentiment for a single client."""
    client = get_object_or_404(Client, pk=pk)
    replies = client.replies.all()
    action_logs = client.action_logs.select_related("campaign")[:20]
    outbound_emails = client.outbound_emails.select_related(
        "campaign", "campaign_run"
    )[:50]
    linkedin_reachouts = client.linkedin_reachouts.all()[:20]
    return render(
        request,
        "outreach/client_thread.html",
        {
            "client": client,
            "replies": replies,
            "action_logs": action_logs,
            "outbound_emails": outbound_emails,
            "linkedin_reachouts": linkedin_reachouts,
        },
    )


def log_linkedin_reachout(request, pk):
    """Manually record a LinkedIn outreach touchpoint for a client."""
    client = get_object_or_404(Client, pk=pk)
    recent_reachouts = client.linkedin_reachouts.all()[:10]

    if request.method == "POST":
        form = LinkedInReachoutForm(request.POST)
        if form.is_valid():
            reachout = form.save(commit=False)
            reachout.client = client
            reachout.save()
            messages.success(
                request,
                f"LinkedIn activity logged for <strong>{client.company_name}</strong>.",
                extra_tags="safe",
            )
            return redirect("outreach:log_linkedin_reachout", pk=client.pk)
    else:
        form = LinkedInReachoutForm()

    return render(
        request,
        "outreach/linkedin_reachout_form.html",
        {
            "client": client,
            "form": form,
            "recent_reachouts": recent_reachouts,
        },
    )


def get_eligible_followup_targets(target_type_filter: str = ""):
    """
    Returns only targets that are strictly eligible for a follow-up nudge:
    - Must have had an initial email sent successfully (status in ['SENT', 'Initial Sent', 'Followup Sent', 'FOLLOWUP_SENT', 'Pinged', 'Follow Up', 'Followup Ready'])
    - Must NOT have replied (no status='REPLIED'/'Replied', has_replied=False, and replied_at is NULL)
    - Must NOT have bounced (no status='BOUNCED'/'Bounced', and bounced_at is NULL)
    - Must NOT be marked IRRELEVANT, ARCHIVED, or REJECTED
    - Must have last_contacted_at populated
    - Follow-up count must not exceed max follow-ups
    """
    from .tasks import _CONTACTED_STATUSES, _MAX_FOLLOWUPS

    max_followups = int(getattr(settings, "MAX_FOLLOWUPS", _MAX_FOLLOWUPS))
    contacted_statuses = list(_CONTACTED_STATUSES) + ["SENT", "Initial Sent", "Followup Sent", "Followup Ready"]

    qs = (
        Client.objects.filter(
            status__in=contacted_statuses,
            has_replied=False,
            replied_at__isnull=True,
            bounced_at__isnull=True,
            last_contacted_at__isnull=False,
            followup_count__lt=max_followups,
        )
        .exclude(email="")
        .exclude(
            Q(
                status__in=[
                    Client.Status.REPLIED,
                    Client.Status.BOUNCED,
                    Client.Status.ARCHIVED,
                    Client.Status.REJECTED,
                    "REPLIED",
                    "Replied",
                    "BOUNCED",
                    "Bounced",
                    "ARCHIVED",
                    "Archived",
                    "Rejected",
                    "Bounced / Undeliverable",
                ]
            )
            | Q(has_replied=True)
            | Q(replied_at__isnull=False)
            | Q(bounced_at__isnull=False)
            | Q(relevance_status=Client.RelevanceStatus.IRRELEVANT)
        )
    )

    if target_type_filter:
        qs = qs.filter(target_type=target_type_filter)

    return qs


def get_due_followups(target_type_filter: str = "") -> list[Client]:
    """Return strictly eligible follow-up targets whose local calendar-day window is due."""
    candidates_qs = get_eligible_followup_targets(target_type_filter=target_type_filter)
    return [c for c in candidates_qs if c.is_followup_due]


def followup_queue(request):
    """
    Follow-Up Queue view (Local execution, strictly manual control).
    GET  — Displays eligible follow-up candidates with elapsed days, next due dates,
           target category (Academic vs Industry), and due badges.
    POST — Dispatches manual follow-up emails for all due candidates (or selected batch).
    """
    guard = _verify_author_attribution()
    if guard is not None:
        return guard
    from .tasks import _MAX_FOLLOWUPS

    target_type_filter = request.GET.get("target_type", "").strip()
    due_only = request.GET.get("due_only", "0") == "1"

    if request.method == "POST":
        mailbox_ready, mailbox_error = _validate_local_mailbox()
        if not mailbox_ready:
            messages.error(request, mailbox_error)
            return redirect("outreach:mailbox_settings")

        # Mandatory synchronous inbox sync before queuing any follow-up batch
        try:
            from .services.inbound_tracker import sync_inbound_emails

            sync_inbound_emails()
        except Exception:
            pass

        candidates_qs = get_eligible_followup_targets(target_type_filter=target_type_filter)

        selected_targets = request.POST.getlist("selected_targets")
        if not selected_targets and request.content_type == "application/json":
            try:
                body_data = json.loads(request.body.decode("utf-8"))
                selected_targets = body_data.get("selected_targets") or body_data.get("target_ids") or []
            except Exception:
                pass

        if selected_targets:
            id_list = [int(x) for x in selected_targets if str(x).isdigit()]
            candidates_qs = candidates_qs.filter(pk__in=id_list)
            candidate_ids = [c.pk for c in candidates_qs]
        else:
            candidate_ids = [c.pk for c in candidates_qs if c.is_followup_due]

        if not candidate_ids:
            messages.info(request, "No follow-ups are eligible or selected for dispatch.")
            return redirect("outreach:followup_queue")

        run = CampaignRun.objects.create(
            operation=CampaignRun.Operation.FOLLOWUP,
            total=len(candidate_ids),
        )
        try:
            send_followups_task.delay(
                run_id=run.pk,
                client_ids=candidate_ids,
            )
            messages.success(
                request,
                f"Dispatched {len(candidate_ids)} follow-up email(s) sequentially with rate limiting.",
            )
        except Exception as exc:
            run.status = CampaignRun.RunStatus.FAILED
            run.current_step = "queueing"
            run.error_message = f"Could not queue follow-ups: {exc}"
            run.finished_at = timezone.now()
            run.save(update_fields=["status", "current_step", "error_message", "finished_at"])
            messages.error(request, f"Failed to send follow-ups: {exc}")

        if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({
                "success": True,
                "run_id": run.pk,
                "count": len(candidate_ids),
                "redirect_url": reverse("outreach:campaign_progress_page", args=[run.pk]),
            })

        return redirect("outreach:campaign_progress_page", run_id=run.pk)

    # Auto-sync inbox (60s cooldown) before rendering follow-up queue
    try:
        from .services.inbound_tracker import sync_inbound_emails_with_cooldown

        sync_inbound_emails_with_cooldown(cooldown_seconds=60)
    except Exception:
        pass

    max_followups = getattr(settings, "MAX_FOLLOWUPS", _MAX_FOLLOWUPS)
    candidates_qs = get_eligible_followup_targets(target_type_filter=target_type_filter).order_by("last_contacted_at")

    candidates = list(candidates_qs)
    for c in candidates:
        c.days_elapsed = get_calendar_days_since_last_contact(c)

    due_candidates = [c for c in candidates if c.is_followup_due]
    due_count = len(due_candidates)
    due_stage_1_count = sum(1 for c in due_candidates if c.next_target_stage == 1)
    due_stage_2_count = sum(1 for c in due_candidates if c.next_target_stage == 2)
    due_stage_3_count = sum(1 for c in due_candidates if c.next_target_stage == 3)

    if due_only:
        candidates = due_candidates

    return render(
        request,
        "outreach/followup_queue.html",
        {
            "candidates": candidates,
            "due_candidates": due_candidates,
            "max_followups": max_followups,
            "due_count": due_count,
            "due_stage_1_count": due_stage_1_count,
            "due_stage_2_count": due_stage_2_count,
            "due_stage_3_count": due_stage_3_count,
            "target_type_filter": target_type_filter,
            "track_filter": target_type_filter,
            "due_only": due_only,
            "academic_count": sum(1 for c in candidates if c.target_type == "Academic"),
            "industry_count": sum(1 for c in candidates if c.target_type == "Industry"),
        },
    )


# Alias for backwards compatibility
run_followups = followup_queue


@require_http_methods(["POST"])
def send_single_followup(request, pk):
    """
    Manually dispatch a single follow-up email to an individual client.
    Enforces synchronous pre-flight inbox sync, atomic row locking,
    3-minute debounce, and idempotency checks.
    """
    mailbox_ready, mailbox_error = _validate_local_mailbox()
    if not mailbox_ready:
        if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": mailbox_error}, status=400)
        messages.error(request, mailbox_error)
        return redirect("outreach:mailbox_settings")

    try:
        from .services.inbound_tracker import sync_inbound_emails

        sync_inbound_emails()
    except Exception:
        pass

    with transaction.atomic():
        client = Client.objects.select_for_update().filter(pk=pk).first()
        if not client:
            if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": False, "error": f"Target #{pk} not found."}, status=404)
            raise Http404(f"Target #{pk} not found.")

        # 1. HARD GUARD: Check Reply Status
        if client.status in {Client.Status.REPLIED, "Replied", "REPLIED"} or client.has_replied or client.replied_at is not None:
            msg = f"Follow-up blocked: {client.email} has already replied to outreach."
            if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": False, "error": msg, "blocked": True}, status=400)
            messages.warning(request, msg)
            return redirect("outreach:followup_queue")

        # 2. HARD GUARD: Check Bounce Status
        if client.status in {Client.Status.BOUNCED, "Bounced", "BOUNCED", "Bounced / Undeliverable"} or client.bounced_at is not None:
            msg = f"Follow-up blocked: {client.email} is an undeliverable/bounced address."
            if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": False, "error": msg, "blocked": True}, status=400)
            messages.warning(request, msg)
            return redirect("outreach:followup_queue")

        # 3. HARD GUARD: Irrelevant, Archived, or Rejected
        if getattr(client, "relevance_status", None) == Client.RelevanceStatus.IRRELEVANT or client.status in {Client.Status.ARCHIVED, Client.Status.REJECTED, "Archived", "Rejected"}:
            msg = f"Follow-up blocked: Target is flagged as {client.relevance_status if getattr(client, 'relevance_status', None) == Client.RelevanceStatus.IRRELEVANT else client.status}."
            if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": False, "error": msg, "blocked": True}, status=400)
            messages.warning(request, msg)
            return redirect("outreach:followup_queue")

        max_followups = getattr(settings, "MAX_FOLLOWUPS", 3)
        if client.followup_count >= max_followups:
            msg = f"Maximum follow-ups ({max_followups}) reached for {client.contact_person}."
            if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": False, "error": msg}, status=400)
            messages.warning(request, msg)
            return redirect("outreach:followup_queue")

        # 3-minute debounce check
        if client.last_contacted_at:
            elapsed = timezone.now() - client.last_contacted_at
            if elapsed < timedelta(minutes=3):
                secs_left = int((timedelta(minutes=3) - elapsed).total_seconds())
                msg = f"Follow-up for {client.contact_person} was recently dispatched {int(elapsed.total_seconds())}s ago. Please wait {secs_left}s before retrying."
                if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
                    return JsonResponse({"success": False, "error": msg, "debounced": True}, status=400)
                messages.warning(request, msg)
                next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
                return redirect(next_url or "outreach:followup_queue")

        # Check in-flight claim
        if client.status in {Client.Status.SENDING, "SENDING", "Sending"}:
            if client.send_claimed_at and (timezone.now() - client.send_claimed_at) < timedelta(minutes=2):
                msg = f"Follow-up for {client.contact_person} is currently being dispatched by an active worker."
                if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
                    return JsonResponse({"success": False, "error": msg, "in_progress": True}, status=400)
                messages.warning(request, msg)
                next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
                return redirect(next_url or "outreach:followup_queue")

        # Mark in-flight claim before queueing task
        client.send_claimed_at = timezone.now()
        client.save(update_fields=["send_claimed_at", "updated_at"])

        run = CampaignRun.objects.create(
            operation=CampaignRun.Operation.FOLLOWUP,
            total=1,
        )

    try:
        send_followups_task.delay(
            run_id=run.pk,
            client_ids=[client.pk],
            force_due=True,
        )
        success_msg = f"Follow-up dispatched to <strong>{client.contact_person}</strong> ({client.email})."
        if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": True, "message": success_msg, "run_id": run.pk})
        messages.success(
            request,
            success_msg,
            extra_tags="safe",
        )
    except Exception as exc:
        with transaction.atomic():
            c_reset = Client.objects.select_for_update().filter(pk=client.pk).first()
            if c_reset:
                c_reset.send_claimed_at = None
                c_reset.save(update_fields=["send_claimed_at", "updated_at"])
        error_msg = f"Could not send follow-up: {exc}"
        if request.content_type == "application/json" or request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "error": error_msg}, status=500)
        messages.error(request, error_msg)

    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
    if next_url:
        return redirect(next_url)
    return redirect("outreach:followup_queue")


@require_http_methods(["POST"])
def generate_draft_view(request, pk):
    """Generate an AI cold email draft using dynamic PromptTemplate and save to client."""
    client = get_object_or_404(Client, pk=pk)
    sender_profile = _resolve_sender_profile()

    from outreach.generator import generate_initial_outreach

    result = _generate_initial_email_result(client, sender_profile)
    if result.can_send and (result.subject or result.body):
        client.draft_subject = result.subject
        client.draft_body = result.body
        client.status = Client.Status.DRAFT_GENERATED
        client.save(
            update_fields=["draft_subject", "draft_body", "status", "updated_at"]
        )
        messages.success(
            request,
            f"AI draft generated for <strong>{client.contact_person}</strong> ({client.company_name}).",
            extra_tags="safe",
        )
    else:
        subj, body = generate_initial_outreach(client)
        if subj or body:
            messages.success(
                request,
                f"AI draft generated for <strong>{client.contact_person}</strong> ({client.company_name}).",
                extra_tags="safe",
            )
        else:
            messages.error(
                request,
                f"Draft generation failed: {result.error or 'Unknown error'}",
            )

    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
    if next_url:
        return redirect(next_url)
    return redirect("outreach:dashboard")


def prompt_studio(request):
    """
    Unified Adaptive Sponsorship Prompt Studio (Optima, IIT Kharagpur).
    Single unified track (`optima_sponsorship`) across 4 editable stages:
      - Stage 0: Initial Sponsorship Pitch (GEMINI_FRONTIER_MODEL + Google Search grounding)
      - Stage 1: Follow-up 1 (3 Days) (GEMINI_LITE_MODEL, no web search)
      - Stage 2: Follow-up 2 (5 Days) (GEMINI_LITE_MODEL, no web search)
      - Stage 3: Follow-up 3 (9 Days) (GEMINI_LITE_MODEL, no web search)
    """
    guard = _verify_author_attribution()
    if guard is not None:
        return guard
    import time
    from google.genai import types
    from .prompt_registry import UNIFIED_TRACK

    test_result = None
    track = UNIFIED_TRACK

    stage_raw = request.GET.get("stage", "0")
    try:
        stage = int(stage_raw)
        if stage not in [0, 1, 2, 3]:
            stage = 0
    except (ValueError, TypeError):
        stage = 0

    campaign_id = request.GET.get("campaign")
    campaign = OutreachCampaign.objects.filter(pk=campaign_id).first() if campaign_id else None

    # Load active unified prompts for this stage
    active_prompts = get_active_prompts(track, stage=stage)
    initial_system = active_prompts["system_prompt"]
    initial_user = active_prompts["user_prompt"]

    if campaign and stage == 0:
        if campaign.system_prompt:
            initial_system = campaign.system_prompt
        if campaign.user_prompt_template:
            initial_user = campaign.user_prompt_template

    form = PromptStudioTestForm(
        request.POST or None,
        initial={
            "stage": stage,
            "system_prompt": initial_system,
            "user_prompt": initial_user,
        },
    )

    if request.method == "POST" and form.is_valid():
        action = request.POST.get("action", "test_prompt")
        c_data = form.cleaned_data
        post_stage = c_data.get("stage")
        if post_stage is None:
            try:
                post_stage = int(request.POST.get("stage", stage))
            except (ValueError, TypeError):
                post_stage = stage
        stage = post_stage

        system_prompt = c_data["system_prompt"] or initial_system
        user_prompt_tpl = c_data["user_prompt"] or initial_user

        # Persist prompt templates to database (PromptTemplate) under unified track
        prompt_obj = PromptTemplate.get_for_stage(stage=stage, track=track)
        prompt_obj.system_instruction = system_prompt
        prompt_obj.jinja_template = user_prompt_tpl
        prompt_obj.save()

        save_prompt_to_disk(track, system_prompt, user_prompt_tpl, stage=stage)
        if campaign and stage == 0:
            campaign.system_prompt = system_prompt
            campaign.user_prompt_template = user_prompt_tpl
            campaign.save(update_fields=["system_prompt", "user_prompt_template"])

        if action in ["save_prompt", "save_and_invalidate"]:
            stage_names = {
                0: "Stage 0: Initial Sponsorship Pitch",
                1: "Stage 1: Follow-up 1 (3 Days)",
                2: "Stage 2: Follow-up 2 (5 Days)",
                3: "Stage 3: Follow-up 3 (9 Days)",
            }
            if action == "save_and_invalidate" or request.POST.get("regenerate_unsent") == "true":
                cleared_count = Client.objects.filter(
                    status__in=[
                        Client.Status.DRAFT_GENERATED,
                        Client.Status.NOT_CONTACTED,
                        "Ready",
                        "DRAFTED",
                        "READY",
                        "Draft Generated",
                        "Not Contacted",
                    ]
                ).update(draft_body="", draft_subject="")
                messages.success(
                    request,
                    f"Saved Optima Sponsorship — {stage_names.get(stage, 'Prompt')} and invalidated {cleared_count} unsent draft(s).",
                )
            else:
                messages.success(
                    request,
                    f"Saved Optima Sponsorship — {stage_names.get(stage, 'Prompt')}. Future generations will use this version.",
                )
            redirect_url = f"{reverse('outreach:prompt_studio')}?stage={stage}"
            if campaign:
                redirect_url += f"&campaign={campaign.pk}"
            return redirect(redirect_url)

        industry_category = c_data.get("industry_category") or Client.IndustryCategory.TECH_SOFTWARE
        association_type = c_data.get("association_type") or Client.AssociationType.AUTO
        sub_industry = c_data.get("industry") or industry_category
        company_notes = c_data.get("recent_papers_or_products") or ""

        contact_dict = {
            "name": c_data["contact_person"],
            "title": c_data.get("title") or "Brand & Partnerships Lead",
            "company": c_data["company_name"],
            "industry_category": industry_category,
            "industry": sub_industry,
            "association_type": association_type,
            "company_notes": company_notes,
            "keywords": f"{industry_category}, {sub_industry}, {company_notes}",
        }
        profile = CandidateProfile.seed_optima_defaults().to_dict()
        tier1 = build_tier1_candidate_context(contact_dict, profile=profile, top_k=3)
        sender_profile = _resolve_sender_profile()

        name_info = parse_contact_name_and_salutation(
            c_data["contact_person"],
            target_type="Industry",
            company=c_data["company_name"],
        )
        first_name = name_info["first_name"] or "there"
        brochure_url = (
            profile.get("brochure_drive_url")
            or profile.get("cv_drive_url")
            or getattr(settings, "BROCHURE_DRIVE_URL", "")
            or getattr(settings, "CV_DRIVE_URL", "")
        )
        sender_name = profile.get("sender_name") or sender_profile.get("sender_name") or "Optima Team"
        sender_designation = profile.get("sender_designation") or "Core Team | Sponsorship & Marketing"
        fest_edition = profile.get("fest_edition") or "Optima 2027"
        past_sponsors_ctx = tier1.get("past_sponsors_context") or tier1.get("formatted_context") or ""

        replacements = {
            "{{contact_person}}": c_data["contact_person"],
            "{{full_name}}": name_info["full_name"],
            "{{recipient_name}}": name_info["full_name"] or first_name,
            "{{recipient_first_name}}": first_name,
            "{{recipient_salutation_name}}": name_info["recipient_salutation_name"],
            "{{salutation}}": name_info["salutation"],
            "{{salutation_greeting}}": name_info["salutation_greeting"],
            "{{first_name}}": first_name,
            "{{company}}": c_data["company_name"],
            "{{company_name}}": c_data["company_name"],
            "{{title}}": c_data.get("title") or "",
            "{{industry_category}}": industry_category,
            "{{industry}}": sub_industry,
            "{{association_type}}": association_type,
            "{{company_notes}}": company_notes,
            "{{recent_papers_or_products}}": company_notes,
            "{{optima_overview}}": tier1.get("core_bio", ""),
            "{{past_sponsors_context}}": past_sponsors_ctx,
            "{{candidate_context}}": tier1.get("formatted_context", ""),
            "{{sender_name}}": sender_name,
            "{{sender_designation}}": sender_designation,
            "{{sender_role}}": sender_designation,
            "{{fest_edition}}": fest_edition,
            "{{BROCHURE_DRIVE_URL}}": brochure_url,
            "{{brochure_drive_url}}": brochure_url,
            "{{CV_DRIVE_URL}}": brochure_url,
            "{{cv_drive_url}}": brochure_url,
        }

        rendered_system_prompt = system_prompt
        assembled_user_prompt = user_prompt_tpl
        for token, val in replacements.items():
            rendered_system_prompt = rendered_system_prompt.replace(token, str(val))
            assembled_user_prompt = assembled_user_prompt.replace(token, str(val))

        from outreach.tasks import format_dynamic_subject
        from outreach.generator import sanitize_subject_line, sanitize_humanized_copy

        sample_prev_subject = ""
        threaded_sample_subject = ""

        if stage > 0:
            sample_prev_subject = format_dynamic_subject(
                "",
                company=c_data["company_name"],
                industry=industry_category,
            )
            threaded_sample_subject = f"Re: {sample_prev_subject}"
            full_prompt = (
                f"{rendered_system_prompt.strip()}\n\n"
                f"RECIPIENT CONTEXT:\n"
                f"- Contact: {name_info['full_name']} ({c_data.get('title') or 'Brand Lead'})\n"
                f"- Company / Brand: {c_data['company_name']}\n"
                f"- Industry Category: {industry_category}\n"
                f"- Previously Sent Email Subject: {sample_prev_subject}\n"
                f"- Expected Thread Subject: {threaded_sample_subject}\n\n"
                f"TEMPLATE REFERENCE:\n{assembled_user_prompt.strip()}\n\n"
                f"TASK:\n"
                f"Generate Follow-up #{stage} maintaining exact thread continuity with subject '{threaded_sample_subject}'. "
                f"Do NOT attach any PDF; link the brochure inline via [here]({brochure_url}). "
                f"Return strictly valid JSON with string fields 'subject' and 'body'."
            )
        else:
            full_prompt = (
                f"OPTIMA FEST CONTEXT (TIER 1):\n{tier1.get('formatted_context', '')}\n\n"
                f"TARGET SPONSOR DETAILS:\n{json.dumps(contact_dict, ensure_ascii=False, indent=2)}\n\n"
                f"REFERENCE STRUCTURE:\n{assembled_user_prompt.strip()}\n\n"
                f"TASK:\n"
                f"Use Google Search grounding on {c_data['company_name']} ({industry_category}) and draft the personalized Stage 0 sponsorship email. "
                f"Return strictly valid JSON with string fields 'subject' and 'body'."
            )

        start_time = time.time()
        generated_subject = ""
        generated_body = ""
        prompt_tokens = 0
        response_tokens = 0
        status_msg = ""

        if _is_vertex_configured():
            try:
                ai_client = _new_gemini_client()
                model_name = (
                    getattr(settings, "GEMINI_FRONTIER_MODEL", "")
                    if int(stage or 0) == 0
                    else getattr(settings, "GEMINI_LITE_MODEL", "")
                ) or _gemini_model_name()

                if int(stage or 0) == 0:
                    # Stage 0: GEMINI_FRONTIER_MODEL with Google Search grounding
                    try:
                        config = types.GenerateContentConfig(
                            system_instruction=rendered_system_prompt,
                            temperature=0.35,
                            max_output_tokens=2048,
                            tools=[types.Tool(google_search=types.GoogleSearch())],
                            thinking_config=types.ThinkingConfig(thinking_level="LOW"),
                        )
                        response = _generate_content_with_retry(
                            ai_client,
                            model=model_name,
                            contents=full_prompt,
                            config=config,
                        )
                    except Exception:
                        config = types.GenerateContentConfig(
                            system_instruction=rendered_system_prompt,
                            temperature=0.35,
                            max_output_tokens=2048,
                            response_mime_type="application/json",
                            response_json_schema=_EMAIL_RESPONSE_SCHEMA,
                        )
                        response = _generate_content_with_retry(
                            ai_client,
                            model=model_name,
                            contents=full_prompt,
                            config=config,
                        )
                else:
                    # Stages 1-3: GEMINI_LITE_MODEL, no web search
                    response = _generate_content_with_retry(
                        ai_client,
                        model=model_name,
                        contents=full_prompt,
                        config=types.GenerateContentConfig(
                            temperature=0.25,
                            max_output_tokens=800,
                            response_mime_type="application/json",
                            response_json_schema=_EMAIL_RESPONSE_SCHEMA,
                            thinking_config=types.ThinkingConfig(thinking_budget=0),
                        ),
                    )

                generated_subject, generated_body = _parse_structured_email_response(response)
                if stage == 0:
                    generated_subject = sanitize_subject_line(
                        generated_subject, company=c_data["company_name"]
                    )
                else:
                    clean_sub = re.sub(
                        r"^(?:re:\s*)+",
                        "",
                        (generated_subject or sample_prev_subject).strip(),
                        flags=re.I,
                    ).strip()
                    generated_subject = f"Re: {clean_sub}"

                usage = getattr(response, "usage_metadata", None)
                if usage:
                    prompt_tokens = getattr(usage, "prompt_token_count", 0) or 0
                    response_tokens = getattr(usage, "candidates_token_count", 0) or 0
                status_msg = f"Generated via Vertex AI ADC ({model_name})"
            except Exception as exc:
                generated_subject = (
                    sanitize_subject_line("", company=c_data["company_name"])
                    if stage == 0
                    else threaded_sample_subject
                )
                generated_body = (
                    f"Simulation mode (Vertex call exception: {exc})\n\n"
                    f"{assembled_user_prompt}"
                )
                status_msg = f"Generation notice: {exc}"
        else:
            generated_subject = (
                sanitize_subject_line("", company=c_data["company_name"])
                if stage == 0
                else threaded_sample_subject
            )
            generated_body = (
                f"Vertex AI ADC not configured in environment.\n\n"
                f"{assembled_user_prompt}"
            )
            status_msg = "Vertex AI ADC not configured"

        if generated_body:
            generated_body = sanitize_humanized_copy(
                generated_body,
                sender_name=sender_name,
                strip_links=(stage == 0),
            )

        duration = round(time.time() - start_time, 2)
        if not prompt_tokens:
            prompt_tokens = max(1, (len(rendered_system_prompt.split()) + len(full_prompt.split())) * 4 // 3)
        if not response_tokens:
            response_tokens = max(
                1,
                (len(generated_subject.split()) + len(generated_body.split())) * 4 // 3,
            )

        test_result = {
            "subject": generated_subject,
            "body": generated_body,
            "prompt_tokens": prompt_tokens,
            "response_tokens": response_tokens,
            "total_tokens": prompt_tokens + response_tokens,
            "duration": duration,
            "status": status_msg,
            "matched_snippets": tier1.get("selected_snippets", []),
            "assembled_prompt": f"=== SYSTEM INSTRUCTION ===\n{rendered_system_prompt}\n\n=== USER PROMPT ===\n{full_prompt}",
        }

    campaigns = OutreachCampaign.objects.all()

    stage_tabs = [
        {"id": 0, "name": "Stage 0: Initial Sponsorship Pitch", "badge": "Frontier + Search"},
        {"id": 1, "name": "Stage 1: Follow-up 1 (3 Days)", "badge": "Lite"},
        {"id": 2, "name": "Stage 2: Follow-up 2 (5 Days)", "badge": "Lite"},
        {"id": 3, "name": "Stage 3: Follow-up 3 (9 Days)", "badge": "Lite"},
    ]

    return render(
        request,
        "outreach/prompt_studio.html",
        {
            "form": form,
            "test_result": test_result,
            "track": track,
            "stage": stage,
            "stage_tabs": stage_tabs,
            "campaigns": campaigns,
            "selected_campaign": campaign,
        },
    )


@csrf_exempt
def save_prompt_studio(request):
    """
    Direct API endpoint for saving Prompt Studio templates to SQLite (PromptTemplate)
    under the unified `optima_sponsorship` track.
    """
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    from .prompt_registry import UNIFIED_TRACK

    data = {}
    if request.content_type == "application/json" and request.body:
        try:
            data = json.loads(request.body)
        except Exception:
            data = {}
    if not data:
        data = request.POST

    stage = data.get("stage", "STAGE_0_INITIAL")
    system_instruction = (
        data.get("system_instruction") or data.get("system_prompt") or ""
    ).strip()
    jinja_template = (
        data.get("jinja_template") or data.get("user_template") or data.get("user_prompt") or ""
    ).strip()

    prompt_obj = PromptTemplate.get_for_stage(stage=stage, track=UNIFIED_TRACK)
    if system_instruction:
        prompt_obj.system_instruction = system_instruction
    if jinja_template:
        prompt_obj.jinja_template = jinja_template
    prompt_obj.save()

    save_prompt_to_disk(
        UNIFIED_TRACK,
        prompt_obj.system_instruction,
        prompt_obj.jinja_template,
        stage=prompt_obj.stage,
    )

    regenerate_unsent = str(data.get("regenerate_unsent", "")).lower() in {"true", "1", "yes"}
    cleared_count = 0
    if regenerate_unsent:
        cleared_count = Target.objects.filter(
            status__in=[
                Client.Status.DRAFT_GENERATED,
                Client.Status.NOT_CONTACTED,
                "Ready",
                "DRAFTED",
                "READY",
                "Draft Generated",
                "Not Contacted",
            ]
        ).update(draft_body="", draft_subject="")

    return JsonResponse({
        "success": True,
        "message": "Optima Sponsorship prompt and template saved successfully! Future generations will use this version.",
        "stage": stage,
        "track": prompt_obj.track,
        "cleared_drafts": cleared_count,
    })


def profile_manager(request):
    """
    Optima Fest Identity, Sponsorship Brochure Sync & Past Sponsors Manager.
    Stores Optima Fest Overview (~60 words), sender identity, Google Drive Brochure link,
    and domain-tagged Past Sponsor / Association proof points in SQLite.
    """
    guard = _verify_author_attribution()
    if guard is not None:
        return guard
    from pathlib import Path
    import json
    from .models import CandidateProfile, ProjectSnippet

    profile_path = Path(DEFAULT_PROFILE_PATH)
    active_profile = CandidateProfile.seed_optima_defaults()

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "save_profile" or not action:
            name_val = (
                request.POST.get("sender_name")
                or request.POST.get("candidate_name")
                or request.POST.get("full_name")
                or active_profile.candidate_name
            ).strip()
            if name_val:
                active_profile.candidate_name = name_val

            desig_val = (
                request.POST.get("sender_designation")
                or request.POST.get("candidate_title")
                or active_profile.sender_designation
            ).strip()
            if desig_val:
                active_profile.sender_designation = desig_val
                active_profile.candidate_title = desig_val
                active_profile.candidate_role = desig_val

            if "fest_edition" in request.POST:
                active_profile.fest_edition = (
                    request.POST.get("fest_edition", "").strip() or "Optima 2027"
                )

            if "core_bio" in request.POST:
                active_profile.core_bio = request.POST.get("core_bio", "").strip()

            drive_url_val = (
                request.POST.get("brochure_drive_url")
                or request.POST.get("cv_drive_url")
                or ""
            ).strip()
            if drive_url_val:
                active_profile.cv_drive_url = drive_url_val

            if "linkedin_url" in request.POST:
                active_profile.linkedin_url = request.POST.get("linkedin_url", "").strip()

            email_val = request.POST.get("sender_email", request.POST.get("email", None))
            if email_val is not None:
                active_profile.email = email_val.strip() or None

            phone_val = request.POST.get("sender_phone", request.POST.get("phone", None))
            if phone_val is not None:
                active_profile.phone = phone_val.strip() or None

            if "website" in request.POST:
                active_profile.website = request.POST.get("website", "").strip() or "https://optima.org.in/"

            if "target_sponsor_criteria" in request.POST or "target_research_domains" in request.POST:
                active_profile.target_research_domains = (
                    request.POST.get("target_sponsor_criteria")
                    if "target_sponsor_criteria" in request.POST
                    else request.POST.get("target_research_domains", "")
                ).strip()

            if "target_exclusion_criteria" in request.POST:
                active_profile.target_exclusion_criteria = request.POST.get(
                    "target_exclusion_criteria", ""
                ).strip()

            active_profile.save()

            # Past Sponsors / Association Proof Points update (only active sponsor rows)
            snippet_titles = (
                request.POST.getlist("snippet_title[]")
                or request.POST.getlist("snippet_title")
            )
            snippet_tags = (
                request.POST.getlist("snippet_tags[]")
                or request.POST.getlist("snippet_tags")
            )
            snippet_summaries = (
                request.POST.getlist("snippet_summary[]")
                or request.POST.getlist("snippet_summary")
            )

            if snippet_titles or snippet_summaries:
                active_profile.snippets.filter(is_active=True).update(is_active=False)
                for idx, (t, tags_str, s) in enumerate(
                    zip(snippet_titles, snippet_tags, snippet_summaries)
                ):
                    t = t.strip()
                    s = s.strip()
                    if t or s:
                        tags = [tag.strip() for tag in tags_str.split(",") if tag.strip()]
                        ProjectSnippet.objects.update_or_create(
                            profile=active_profile,
                            title=t or f"Past Sponsor {idx+1}",
                            defaults={
                                "tags": ", ".join(tags),
                                "summary": s,
                                "order": idx,
                                "is_active": True,
                            },
                        )

            updated_dict = active_profile.to_dict()
            try:
                profile_path.parent.mkdir(parents=True, exist_ok=True)
                with open(profile_path, "w", encoding="utf-8") as fh:
                    json.dump(updated_dict, fh, indent=2, ensure_ascii=False)
            except Exception as e:
                logger.warning("Could not sync Optima profile to disk JSON: %s", e)

            if (
                request.headers.get("x-requested-with") == "XMLHttpRequest"
                or request.content_type == "application/json"
            ):
                return JsonResponse(
                    {
                        "success": True,
                        "message": "Optima Fest Profile & Past Sponsors updated successfully!",
                        "profile": updated_dict,
                    }
                )

            messages.success(
                request,
                "Optima Fest Overview, Sender Identity, and Past Sponsors saved to database.",
            )
            return redirect("outreach:profile_manager")

        elif action in {"refresh_brochure_cache", "refresh_cv_cache"}:
            drive_url = (
                request.POST.get("brochure_drive_url", "").strip()
                or request.POST.get("cv_drive_url", "").strip()
                or active_profile.cv_drive_url
            )
            if drive_url:
                active_profile.cv_drive_url = drive_url
                active_profile.save(update_fields=["cv_drive_url", "updated_at"])

            from outreach.utils.brochure_loader import download_and_cache_brochure, DriveDownloadError

            try:
                cache_path, pdf_bytes = download_and_cache_brochure(
                    drive_url=drive_url, force_refresh=True
                )
                size_kb = round(len(pdf_bytes) / 1024, 1)
                messages.success(
                    request,
                    f"Optima Sponsorship Brochure downloaded from Google Drive and cached ({size_kb} KB at {cache_path.name}).",
                )
            except DriveDownloadError as drive_err:
                messages.error(
                    request,
                    f"Google Drive brochure download failed: {drive_err.message}. {drive_err.diagnosis}",
                )
            except Exception as exc:
                messages.error(request, f"Could not refresh brochure from Google Drive: {exc}")
            return redirect("outreach:profile_manager")

    profile = active_profile.to_dict()

    from outreach.utils.brochure_loader import get_cached_brochure_status
    cached_status = get_cached_brochure_status()
    brochure_pdf_exists = cached_status["exists"]
    brochure_pdf_size_kb = cached_status["size_kb"]
    brochure_pdf_filename = "Optima_IITKGP_Association_Proposal.pdf"
    if brochure_pdf_exists:
        brochure_path = Path(cached_status["path"])
    else:
        brochure_path = resolve_cv_attachment_path(profile)
        brochure_pdf_exists = brochure_path.exists() if brochure_path else False
        brochure_pdf_size_kb = round(brochure_path.stat().st_size / 1024, 1) if brochure_pdf_exists else 0

    snippets = profile.get("snippets", [])
    return render(
        request,
        "outreach/profile_manager.html",
        {
            "profile": profile,
            "snippets": snippets,
            "core_bio_word_count": len(profile.get("core_bio", "").split()),
            "cv_pdf_exists": brochure_pdf_exists,
            "cv_pdf_size_kb": brochure_pdf_size_kb,
            "cv_pdf_filename": brochure_pdf_filename,
            "brochure_pdf_exists": brochure_pdf_exists,
            "brochure_pdf_size_kb": brochure_pdf_size_kb,
            "brochure_pdf_filename": brochure_pdf_filename,
            "brochure_attachment_path": str(brochure_path) if brochure_path else "",
        },
    )


def download_cv(request):
    """Serve cached Optima Sponsorship Brochure PDF directly to preview or download."""
    from pathlib import Path
    from outreach.utils.brochure_loader import get_cached_brochure_status

    cached_status = get_cached_brochure_status()
    if cached_status["exists"]:
        cache_path = Path(cached_status["path"])
    else:
        profile_path = Path(DEFAULT_PROFILE_PATH)
        profile = load_candidate_profile(profile_path)
        brochure_path = resolve_cv_attachment_path(profile)
        if not brochure_path or not brochure_path.exists():
            raise Http404("Optima Sponsorship Brochure PDF not found in cache or local storage.")
        cache_path = brochure_path

    return FileResponse(
        open(cache_path, "rb"),
        content_type="application/pdf",
        as_attachment=False,
        filename="Optima_IITKGP_Association_Proposal.pdf",
    )


def campaign_list(request):
    """List editable campaign templates."""
    campaigns = OutreachCampaign.objects.all()
    return render(
        request, "outreach/campaign_list.html", {"campaigns": campaigns}
    )


def campaign_edit(request, pk=None):
    """Create or update a campaign template."""
    campaign = get_object_or_404(OutreachCampaign, pk=pk) if pk else None
    form = OutreachCampaignForm(request.POST or None, instance=campaign)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, f"Campaign template '{saved.name}' saved.")
        return redirect("outreach:campaign_list")
    return render(
        request,
        "outreach/campaign_form.html",
        {"form": form, "campaign": campaign},
    )


def mailbox_settings(request):
    """Configure sender identity and mailbox credentials for the local operator."""
    profile = get_local_mailbox()
    resolved = _resolve_sender_profile()

    if request.method == "POST":
        form = MailboxSettingsForm(request.POST)
        if form.is_valid():
            profile.sender_name = form.cleaned_data["sender_name"]
            profile.sender_role = form.cleaned_data["sender_role"]
            profile.mailbox_email = form.cleaned_data["mailbox_email"]
            if form.cleaned_data["mailbox_app_password"]:
                profile.mailbox_app_password = form.cleaned_data["mailbox_app_password"]
            profile.save()
            messages.success(request, "Mailbox settings updated.")
            return redirect("outreach:mailbox_settings")
    else:
        form = MailboxSettingsForm(
            initial={
                "sender_name": profile.sender_name or resolved["sender_name"],
                "sender_role": profile.sender_role or resolved["sender_role"],
                "mailbox_email": profile.mailbox_email or resolved["mailbox_email"],
            }
        )

    return render(
        request,
        "outreach/mailbox_settings.html",
        {"form": form, "profile": profile, "sender_profile": resolved},
    )
