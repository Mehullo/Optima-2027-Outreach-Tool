import re

from django import forms
from django.utils import timezone

from .models import Client, LinkedInReachout, OutreachCampaign

_TEXT_INPUT = {"class": "form-control"}
_SELECT = {"class": "form-select"}
_TEXTAREA = {"class": "form-control", "rows": 3}
MAX_CONTACT_IMPORT_BYTES = 5 * 1024 * 1024


class ClientForm(forms.ModelForm):
    """Full create / edit form for a Corporate Sponsor Target record."""

    class Meta:
        model = Client
        fields = [
            "industry_category",
            "association_type",
            "company_name",
            "contact_person",
            "email",
            "title",
            "industry",
            "research_lab",
            "recent_papers_or_products",
            "phone",
            "city",
            "state",
            "country",
            "website",
            "linkedin_url",
            "keywords",
            "status",
        ]
        widgets = {
            "industry_category": forms.Select(attrs=_SELECT),
            "association_type": forms.Select(attrs=_SELECT),
            "company_name": forms.TextInput(
                attrs={**_TEXT_INPUT, "placeholder": "e.g. Ather Energy, Red Bull, PhysicsWallah, Databricks"}
            ),
            "contact_person": forms.TextInput(
                attrs={**_TEXT_INPUT, "placeholder": "e.g. Rohan Mehta"}
            ),
            "email": forms.EmailInput(attrs=_TEXT_INPUT),
            "title": forms.TextInput(
                attrs={**_TEXT_INPUT, "placeholder": "e.g. Head of Brand Marketing, VP Partnerships, Campus Lead"}
            ),
            "industry": forms.TextInput(
                attrs={**_TEXT_INPUT, "placeholder": "e.g. Electric Mobility, Energy Drinks, Cloud Analytics"}
            ),
            "research_lab": forms.TextInput(
                attrs={**_TEXT_INPUT, "placeholder": "e.g. Youth Marketing / Brand Partnerships Division"}
            ),
            "recent_papers_or_products": forms.Textarea(
                attrs={
                    **_TEXTAREA,
                    "rows": 3,
                    "placeholder": "e.g. Recently launched EV scooter line targeting college youth; open to campus showcases",
                }
            ),
            "phone": forms.TextInput(attrs=_TEXT_INPUT),
            "city": forms.TextInput(attrs=_TEXT_INPUT),
            "state": forms.TextInput(attrs=_TEXT_INPUT),
            "country": forms.TextInput(attrs=_TEXT_INPUT),
            "website": forms.URLInput(attrs=_TEXT_INPUT),
            "linkedin_url": forms.URLInput(attrs=_TEXT_INPUT),
            "keywords": forms.Textarea(
                attrs={**_TEXTAREA, "placeholder": "Comma-separated brand tags, campaigns, or pitch notes"}
            ),
            "status": forms.Select(attrs=_SELECT),
        }
        labels = {
            "industry_category": "Industry Category",
            "association_type": "Association Format Hint",
            "company_name": "Company / Brand",
            "contact_person": "Contact Name",
            "title": "Designation / Role",
            "industry": "Sub-Sector / Domain",
            "research_lab": "Division / Brand Team",
            "recent_papers_or_products": "Notes / Pitch Context",
            "linkedin_url": "LinkedIn URL",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["status"].choices = [
            choice for choice in Client.Status.choices
            if choice[0] != Client.Status.SENDING
        ]


class ClientStatusForm(forms.ModelForm):
    class Meta:
        model = Client
        fields = ["status"]
        widgets = {
            "status": forms.Select(attrs={"class": "form-select"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["status"].choices = [
            choice for choice in Client.Status.choices
            if choice[0] != Client.Status.SENDING
        ]


class ContactImportForm(forms.Form):
    INDUSTRY_IMPORT_CHOICES = [
        ("", 'Auto-detect from CSV "Industry" column'),
        *Client.IndustryCategory.choices,
    ]

    csv_file = forms.FileField(
        label="Contacts CSV / Excel file",
        widget=forms.ClearableFileInput(
            attrs={"class": "form-control", "accept": ".csv,.xlsx,.xls"}
        ),
    )
    industry_category = forms.ChoiceField(
        choices=INDUSTRY_IMPORT_CHOICES,
        required=False,
        initial="",
        widget=forms.Select(attrs=_SELECT),
        label="Batch Industry Tag",
        help_text='Choose "Auto-detect" to normalize each row\'s Industry/Sector column, or tag the entire CSV with one industry.',
    )
    association_type = forms.ChoiceField(
        choices=Client.AssociationType.choices,
        required=False,
        initial=Client.AssociationType.AUTO,
        widget=forms.Select(attrs=_SELECT),
        label="Default Association Format Hint",
        help_text="Leave on Auto so Vertex AI automatically chooses the highest-ROI pitch format per industry.",
    )
    skip_unverified = forms.BooleanField(
        required=False,
        initial=False,
        label='Skip rows where Email Status is explicitly "Unverified"',
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    def clean_csv_file(self):
        uploaded = self.cleaned_data["csv_file"]
        name_lower = uploaded.name.lower()
        if not (name_lower.endswith(".csv") or name_lower.endswith(".xlsx") or name_lower.endswith(".xls")):
            raise forms.ValidationError("Upload a valid CSV or Excel file (.csv, .xlsx, .xls).")
        if uploaded.size > MAX_CONTACT_IMPORT_BYTES:
            max_mb = MAX_CONTACT_IMPORT_BYTES // (1024 * 1024)
            raise forms.ValidationError(f"File must be {max_mb} MB or smaller.")
        return uploaded


class CampaignLaunchForm(forms.Form):
    """Validate the campaign selection and explicit bulk-send confirmation."""

    campaign_id = forms.ModelChoiceField(
        queryset=OutreachCampaign.objects.none(),
        required=False,
        empty_label="— Default Internship Cold Outreach Template —",
        widget=forms.Select(attrs={"class": "form-select"}),
        label="Outreach template & track",
    )
    confirm_send = forms.BooleanField(
        required=True,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
        error_messages={
            "required": "Confirm the recipient count before launching the outreach run."
        },
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["campaign_id"].queryset = OutreachCampaign.objects.all()


class OutreachCampaignForm(forms.ModelForm):
    persona_type = forms.ChoiceField(
        choices=OutreachCampaign.PersonaType.choices,
        required=False,
        initial=OutreachCampaign.PersonaType.ACADEMIC,
        widget=forms.Select(attrs=_SELECT),
    )
    _placeholder_re = re.compile(
        r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}"
        r"|(?<!\{)\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}(?!\})"
    )
    _allowed_placeholders = {
        "first_name", "last_name", "full_name", "contact_person", "title",
        "salutation", "company", "company_name", "industry", "keywords",
        "research_lab", "recent_papers_or_products", "website", "linkedin_url",
        "city", "state", "country", "location", "sender_name", "sender_role",
        "sender_email", "email_body", "candidate_context",
    }

    class Meta:
        model = OutreachCampaign
        fields = [
            "name",
            "persona_type",
            "target_industry",
            "subject_template",
            "email_template",
            "system_prompt",
            "user_prompt_template",
        ]
        widgets = {
            "name": forms.TextInput(attrs=_TEXT_INPUT),
            "persona_type": forms.Select(attrs=_SELECT),
            "target_industry": forms.TextInput(
                attrs={**_TEXT_INPUT, "placeholder": "e.g. Computer Science, AI, Robotics, FinTech, or All"}
            ),
            "subject_template": forms.TextInput(attrs=_TEXT_INPUT),
            "email_template": forms.Textarea(
                attrs={**_TEXTAREA, "rows": 10, "spellcheck": "true"}
            ),
            "system_prompt": forms.Textarea(
                attrs={
                    **_TEXTAREA,
                    "rows": 5,
                    "placeholder": "Optional system prompt override. Leave blank for default role persona.",
                }
            ),
            "user_prompt_template": forms.Textarea(
                attrs={
                    **_TEXTAREA,
                    "rows": 7,
                    "placeholder": "Optional user prompt template override. Supports {{first_name}}, {{company}}, {{candidate_context}}, etc.",
                }
            ),
        }
        labels = {
            "persona_type": "Outreach Track Persona",
            "target_industry": "Domain / Department Filter",
            "subject_template": "Subject Line Template",
            "email_template": "Email Wrapper Template",
            "system_prompt": "System Prompt Override (Prompt Studio)",
            "user_prompt_template": "User Prompt Template Override (Prompt Studio)",
        }

    def clean_persona_type(self):
        return self.cleaned_data.get("persona_type") or OutreachCampaign.PersonaType.ACADEMIC

    def _clean_template(self, field_name):
        value = self.cleaned_data.get(field_name, "")
        if not value:
            return value
        placeholders = {
            (match.group(1) or match.group(2)).lower()
            for match in self._placeholder_re.finditer(value)
        }
        unknown = placeholders - self._allowed_placeholders
        if unknown:
            raise forms.ValidationError(
                f"Unknown placeholder(s): {', '.join(sorted(unknown))}."
            )
        return value

    def clean_subject_template(self):
        return self._clean_template("subject_template")

    def clean_email_template(self):
        return self._clean_template("email_template")

    def clean_user_prompt_template(self):
        return self._clean_template("user_prompt_template")


class PromptStudioTestForm(forms.Form):
    """Interactive form in Prompt Studio to test unified Optima sponsorship generation."""

    stage = forms.IntegerField(
        required=False,
        initial=0,
        widget=forms.HiddenInput(),
    )
    industry_category = forms.ChoiceField(
        label="Industry Category",
        choices=Client.IndustryCategory.choices,
        initial=Client.IndustryCategory.TECH_SOFTWARE,
        widget=forms.Select(attrs=_SELECT),
    )
    association_type = forms.ChoiceField(
        label="Association Format Hint",
        choices=Client.AssociationType.choices,
        required=False,
        initial=Client.AssociationType.AUTO,
        widget=forms.Select(attrs=_SELECT),
    )
    company_name = forms.CharField(
        label="Company / Brand",
        initial="Databricks",
        widget=forms.TextInput(attrs=_TEXT_INPUT),
    )
    contact_person = forms.CharField(
        label="Contact Name",
        initial="Rohan Sharma",
        widget=forms.TextInput(attrs=_TEXT_INPUT),
    )
    title = forms.CharField(
        label="Designation / Role",
        initial="Head of University Relations & Developer Advocacy",
        required=False,
        widget=forms.TextInput(attrs=_TEXT_INPUT),
    )
    industry = forms.CharField(
        label="Sub-Sector / Domain (Optional)",
        initial="Data Intelligence & AI Platform",
        required=False,
        widget=forms.TextInput(attrs=_TEXT_INPUT),
    )
    recent_papers_or_products = forms.CharField(
        label="Company Notes / Pitch Context",
        initial="Expanding campus AI/data engineering community across premier Indian tech institutes",
        required=False,
        widget=forms.TextInput(attrs=_TEXT_INPUT),
    )
    system_prompt = forms.CharField(
        label="System Prompt",
        required=False,
        widget=forms.Textarea(attrs={**_TEXTAREA, "rows": 14, "style": "font-family: monospace; font-size: 0.88rem; line-height: 1.45;"}),
    )
    user_prompt = forms.CharField(
        label="User Prompt / Template",
        required=False,
        widget=forms.Textarea(attrs={**_TEXTAREA, "rows": 8, "style": "font-family: monospace; font-size: 0.88rem; line-height: 1.45;"}),
    )


class LinkedInReachoutForm(forms.ModelForm):
    happened_at = forms.DateTimeField(
        input_formats=["%Y-%m-%dT%H:%M"],
        widget=forms.DateTimeInput(
            attrs={**_TEXT_INPUT, "type": "datetime-local"},
            format="%Y-%m-%dT%H:%M",
        ),
    )

    class Meta:
        model = LinkedInReachout
        fields = ["reachout_type", "happened_at", "notes"]
        widgets = {
            "reachout_type": forms.Select(attrs=_SELECT),
            "notes": forms.Textarea(
                attrs={
                    **_TEXTAREA,
                    "rows": 4,
                    "placeholder": "Optional context, message summary, or outcome.",
                }
            ),
        }
        labels = {
            "reachout_type": "LinkedIn Activity",
            "happened_at": "When it happened",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        happened_at = self.instance.happened_at if self.instance.pk else timezone.now()
        self.initial.setdefault(
            "happened_at",
            timezone.localtime(happened_at).strftime("%Y-%m-%dT%H:%M"),
        )


class MailboxSettingsForm(forms.Form):
    sender_name = forms.CharField(
        max_length=150,
        required=False,
        widget=forms.TextInput(attrs={**_TEXT_INPUT, "placeholder": "Defaults to candidate name in Profile Manager"}),
    )
    sender_role = forms.CharField(
        max_length=150,
        required=False,
        widget=forms.TextInput(
            attrs={**_TEXT_INPUT, "placeholder": "e.g. B.Tech Computer Science Undergraduate"}
        ),
    )
    mailbox_email = forms.EmailField(
        required=False,
        widget=forms.EmailInput(attrs={**_TEXT_INPUT, "placeholder": "Gmail address used for SMTP send & IMAP scan"}),
    )
    mailbox_app_password = forms.CharField(
        required=False,
        widget=forms.PasswordInput(
            attrs={**_TEXT_INPUT, "placeholder": "16-character Gmail App Password (leave blank to keep current)"},
            render_value=False,
        ),
    )
