from datetime import timedelta
from django.conf import settings
from django.db import models
from django.contrib.auth.models import User
from django.core.validators import URLValidator
from django.utils import timezone

from .fields import EncryptedTextField


def get_calendar_days_since_last_contact(target) -> int:
    """
    Calculates whole calendar days elapsed using local timezone dates,
    ignoring the exact hour/minute the previous email was sent.
    Example: Sent Monday 11:30 PM -> Eligible Thursday 12:01 AM (3 calendar days).
    """
    if not target.last_contacted_at:
        return 0

    today_local = timezone.localdate()
    last_contact_local = timezone.localtime(target.last_contacted_at).date()
    return (today_local - last_contact_local).days


class Client(models.Model):
    class TargetType(models.TextChoices):
        ACADEMIC = "Academic", "Academic (Legacy)"
        INDUSTRY = "Industry", "Corporate / Industry"

    class IndustryCategory(models.TextChoices):
        AUTOMOBILE = "Automobile", "Automobile"
        FMCG = "FMCG", "FMCG"
        FOOD_BEVERAGE = "Food & Beverage", "Food & Beverage"
        EDTECH = "EdTech", "EdTech"
        ENTERTAINMENT_MEDIA = "Entertainment & Media", "Entertainment & Media"
        TECH_SOFTWARE = "Tech & Software", "Tech & Software"
        SUPPLY_CHAIN = "Supply Chain & Logistics", "Supply Chain & Logistics"
        FINANCE_FINTECH = "Finance & FinTech", "Finance & FinTech"
        CONSULTING_ANALYTICS = "Consulting & Analytics", "Consulting & Analytics"
        CONSUMER_LIFESTYLE = "Consumer & Lifestyle", "Consumer & Lifestyle"
        MANUFACTURING_INDUSTRIAL = "Manufacturing & Industrial", "Manufacturing & Industrial"
        HEALTHCARE_PHARMA = "Healthcare & Pharma", "Healthcare & Pharma"
        OTHER = "Other", "Other"

    class AssociationType(models.TextChoices):
        AUTO = "Auto", "Auto (AI Decides)"
        TITLE_MAJOR = "Title / Major Sponsor", "Title / Major Sponsor"
        HACKATHON_CASE = "Hackathon / Case Competition", "Hackathon / Case Competition"
        WORKSHOP_SEMINAR = "Workshop / Seminar", "Workshop / Seminar"
        STALL_BRANDING = "On-Campus Stall & Branding", "On-Campus Stall & Branding"

    class Status(models.TextChoices):
        # Local Lifecycle State Machine
        DRAFT_GENERATED = "Draft Generated", "Draft Generated"
        INITIAL_SENT = "Initial Sent", "Initial Sent"
        FOLLOWUP_READY = "Followup Ready", "Followup Ready"
        FOLLOWUP_SENT = "Followup Sent", "Followup Sent"
        BOUNCED = "Bounced", "Bounced / Undeliverable"
        ARCHIVED = "Archived", "Archived"
        # Legacy/Intermittent compatible states
        NOT_CONTACTED = "Not Contacted", "Not Contacted"
        SENDING = "Sending", "Sending"
        PINGED = "Pinged", "Pinged"
        REPLIED = "Replied", "Replied"
        FOLLOW_UP = "Follow Up", "Follow Up"
        MEETING_SET = "Meeting Set", "Meeting Set"
        REJECTED = "Rejected", "Rejected"

    class Sentiment(models.TextChoices):
        UNKNOWN = "Unknown", "Unknown"
        POSITIVE = "Positive", "Positive"
        INTERESTED = "Interested", "Interested"
        NEUTRAL = "Neutral", "Neutral"
        NEGATIVE = "Negative", "Negative"
        NOT_INTERESTED = "Not Interested", "Not Interested"

    class FollowupStage(models.IntegerChoices):
        INITIAL = 0, "Initial Sent"
        STAGE_1 = 1, "Follow-up 1 (3 Days)"
        STAGE_2 = 2, "Follow-up 2 (5 Days)"
        STAGE_3 = 3, "Follow-up 3 (9 Days)"
        COMPLETED = 4, "Completed / No Response"

    target_type = models.CharField(
        max_length=20,
        choices=TargetType.choices,
        default=TargetType.INDUSTRY,
        blank=True,
        help_text="Legacy field retained for migration safety; active routing uses industry_category.",
    )
    industry_category = models.CharField(
        max_length=50,
        choices=IndustryCategory.choices,
        default=IndustryCategory.OTHER,
        blank=True,
        help_text="Corporate industry category used to adapt Optima sponsorship pitches.",
    )
    association_type = models.CharField(
        max_length=60,
        choices=AssociationType.choices,
        default=AssociationType.AUTO,
        blank=True,
        help_text="Optional partnership format hint; leave on Auto for AI to decide.",
    )
    company_name = models.CharField(
        max_length=255,
        help_text="Corporate brand or company name.",
    )
    contact_person = models.CharField(
        max_length=255,
        help_text="Corporate decision-maker / brand or marketing lead name.",
    )
    email = models.EmailField(unique=True)
    title = models.CharField(
        max_length=150,
        blank=True,
        help_text="Designation / Role, e.g. Head of Marketing, Brand Manager, VP Engineering.",
    )
    industry = models.CharField(
        max_length=100,
        blank=True,
        help_text="Specific industry sub-sector or business domain.",
    )
    research_lab = models.CharField(
        max_length=255,
        blank=True,
        help_text="Division, Brand Team, or Business Unit (optional).",
    )
    recent_papers_or_products = models.TextField(
        blank=True,
        help_text="Company notes, product launches, campaigns, or pitch context.",
    )
    phone = models.CharField(max_length=50, blank=True)
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, blank=True)
    website = models.URLField(
        blank=True, validators=[URLValidator(schemes=["http", "https"])]
    )
    linkedin_url = models.URLField(
        blank=True, validators=[URLValidator(schemes=["http", "https"])]
    )
    keywords = models.TextField(
        blank=True, help_text="Comma-separated research topics or tech tags."
    )
    status = models.CharField(
        max_length=30,
        choices=Status.choices,
        default=Status.NOT_CONTACTED,
    )
    sentiment = models.CharField(
        max_length=20,
        choices=Sentiment.choices,
        default=Sentiment.UNKNOWN,
    )
    has_replied = models.BooleanField(default=False)
    reply_snippet = models.TextField(blank=True, help_text="Preview of latest reply")
    last_reply_at = models.DateTimeField(null=True, blank=True)
    replied_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when reply was detected.")
    is_warm_lead = models.BooleanField(
        default=False,
        help_text="True if the target's reply indicates positive/warm interest.",
    )
    reply_sentiment = models.CharField(
        max_length=50,
        default="Unknown",
        help_text="Batched AI reply sentiment (Warm / Positive, Neutral / Info, Declined, Auto-Reply).",
    )
    professor_work_brief = models.TextField(
        blank=True,
        null=True,
        help_text="Concise AI-generated brief of the professor's research & expected internship work.",
    )
    priority_rank = models.IntegerField(
        blank=True,
        null=True,
        help_text="AI-assigned priority rank (#1, #2, ...) among warm leads.",
    )
    priority_reason = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="1-line AI rationale for priority ranking.",
    )
    meeting_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Scheduled or completed meeting/interview date and time.",
    )
    meeting_notes = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Optional meeting link or outcome notes.",
    )
    bounce_reason = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Reason for delivery failure or bounce (e.g. 550 User unknown).",
    )
    bounced_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when bounce was detected.")
    class RelevanceStatus(models.TextChoices):
        UNCHECKED = "UNCHECKED", "Unchecked"
        RELEVANT = "RELEVANT", "Relevant"
        IRRELEVANT = "IRRELEVANT", "Irrelevant"

    RELEVANCE_CHOICES = RelevanceStatus.choices

    relevance_status = models.CharField(
        max_length=20,
        choices=RelevanceStatus.choices,
        default=RelevanceStatus.UNCHECKED,
        help_text="AI relevancy classification against target research profile.",
    )
    relevance_reason = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="AI rationale for relevancy classification",
    )
    followup_count = models.PositiveIntegerField(default=0)
    followup_stage = models.PositiveSmallIntegerField(
        choices=FollowupStage.choices,
        default=FollowupStage.INITIAL,
        help_text="Current follow-up stage (0=Initial, 1=3 Days, 2=5 Days, 3=9 Days, 4=Completed).",
    )
    initial_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Timestamp when initial email was sent.",
    )
    next_followup_at = models.DateTimeField(null=True, blank=True)
    next_followup_due_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Calculated due timestamp for the next follow-up tier.",
    )
    last_contacted_at = models.DateTimeField(null=True, blank=True)
    last_message_id = models.CharField(
        max_length=255,
        blank=True,
        help_text="Message-ID of the last sent outbound email for threading.",
    )
    draft_subject = models.CharField(max_length=998, blank=True)
    draft_body = models.TextField(blank=True)
    assigned_to = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_clients",
        help_text="Team member responsible for this client. Null = shared pool.",
    )
    send_claimed_at = models.DateTimeField(null=True, blank=True)
    send_claimed_by = models.ForeignKey(
        "CampaignRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="claimed_clients",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["company_name"]

    def __str__(self):
        return f"{self.company_name} — {self.contact_person} ({self.status})"

    def save(self, *args, **kwargs):
        self.email = (self.email or "").strip().lower()
        if self.draft_body is None:
            self.draft_body = ""
        if self.draft_subject is None:
            self.draft_subject = ""
        super().save(*args, **kwargs)

    @property
    def next_target_stage(self) -> int:
        """Upcoming follow-up stage number (1, 2, 3, or 4 if completed)."""
        return min(self.followup_stage + 1, self.FollowupStage.COMPLETED)

    @property
    def next_stage_label(self) -> str:
        stage_labels = {
            1: "Follow-up 1 (3 Days)",
            2: "Follow-up 2 (5 Days)",
            3: "Follow-up 3 (9 Days)",
            4: "Completed",
        }
        return stage_labels.get(self.next_target_stage, "Completed")

    def compute_next_due_date(self, stage: int, reference_time=None):
        """
        Compute dynamic due date based on calendar-day progression:
        - Stage 0 -> 1: reference_time + 3 calendar days
        - Stage 1 -> 2: reference_time + 5 calendar days
        - Stage 2 -> 3: reference_time + 9 calendar days
        - Stage 3 -> 4: None (Completed)
        """
        ref = reference_time or timezone.now()
        if stage == self.FollowupStage.INITIAL:  # 0 -> Stage 1 (+3d)
            return ref + timedelta(days=3)
        elif stage == self.FollowupStage.STAGE_1:  # 1 -> Stage 2 (+5d)
            return ref + timedelta(days=5)
        elif stage == self.FollowupStage.STAGE_2:  # 2 -> Stage 3 (+9d)
            return ref + timedelta(days=9)
        return None

    @property
    def calendar_days_since_last_contact(self) -> int:
        """Whole local calendar days elapsed since last_contacted_at."""
        return get_calendar_days_since_last_contact(self)

    @property
    def is_followup_due(self) -> bool:
        """Return True if follow-up window has elapsed (by local calendar date) and client is ready."""
        # Strict exclusion of replied, bounced, archived, rejected, or irrelevant contacts
        if self.has_replied or self.replied_at is not None or self.bounced_at is not None:
            return False
        if self.status in {self.Status.REPLIED, self.Status.ARCHIVED, self.Status.REJECTED, self.Status.BOUNCED, "Bounced", "Replied", "Archived"}:
            return False
        if getattr(self, "relevance_status", None) == self.RelevanceStatus.IRRELEVANT:
            return False
        if self.followup_stage >= self.FollowupStage.COMPLETED:
            return False
        max_followups = getattr(settings, "MAX_FOLLOWUPS", 3)
        if self.followup_count >= max_followups:
            return False
        if self.status == self.Status.FOLLOWUP_READY:
            return True

        today_local = timezone.localdate()
        if self.next_followup_due_at:
            due_local = timezone.localtime(self.next_followup_due_at).date()
            if today_local >= due_local:
                return True
        if self.next_followup_at:
            due_local = timezone.localtime(self.next_followup_at).date()
            if today_local >= due_local:
                return True
        if not self.last_contacted_at:
            return False
        intervals = getattr(settings, "FOLLOWUP_INTERVALS_DAYS", [3, 5, 9])
        gap_idx = min(self.followup_count, len(intervals) - 1)
        last_contact_local = timezone.localtime(self.last_contacted_at).date()
        return today_local >= last_contact_local + timedelta(days=intervals[gap_idx])

    @property
    def next_followup_due(self):
        """Convenience alias for next_followup_due_at or next_followup_at."""
        return self.next_followup_due_at or self.next_followup_at

    @next_followup_due.setter
    def next_followup_due(self, value):
        self.next_followup_due_at = value
        self.next_followup_at = value

    @property
    def first_name(self) -> str:
        parts = (self.contact_person or "").strip().split()
        return parts[0] if parts else ""

    @property
    def full_name(self) -> str:
        return self.contact_person

    @property
    def department(self) -> str:
        return self.industry

    @property
    def university(self) -> str:
        return self.company_name

    @property
    def recent_papers(self) -> str:
        return self.recent_papers_or_products

    @property
    def company_notes(self) -> str:
        return self.recent_papers_or_products

    @company_notes.setter
    def company_notes(self, value: str):
        self.recent_papers_or_products = value or ""

    @property
    def comments(self) -> str:
        return self.keywords


class OutreachCampaign(models.Model):
    class PersonaType(models.TextChoices):
        ACADEMIC = "Academic", "Academic Research (Professor / Research Group)"
        STARTUP = "Startup", "Tech & Product (Founder / CTO)"
        GENERAL = "General", "General Internship Outreach"

    name = models.CharField(max_length=255, unique=True)
    persona_type = models.CharField(
        max_length=20,
        choices=PersonaType.choices,
        default=PersonaType.ACADEMIC,
        help_text="Target role track for AI persona styling.",
    )
    system_prompt = models.TextField(
        blank=True,
        help_text="Custom system prompt override for Prompt Studio. Leave empty to use default persona prompt.",
    )
    user_prompt_template = models.TextField(
        blank=True,
        help_text="Custom user prompt template override. Supports {{first_name}}, {{company}}, {{candidate_context}}, etc.",
    )
    email_template = models.TextField(
        help_text="Use {{first_name}}, {{company}}, {{email_body}}, etc. as placeholders.",
        default="Hello {{first_name}},\n\n{{email_body}}\n\nBest regards,\n{{sender_name}}\n{{sender_role}}",
    )
    subject_template = models.CharField(
        max_length=500,
        default="Prospective Research Internship Inquiry — {{company}}",
        help_text="Subject template. Supports placeholders.",
    )
    target_industry = models.CharField(
        max_length=100,
        default="All",
        help_text="Domain filter (e.g. Computer Science, AI, Robotics, FinTech, or All).",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} [{self.persona_type}] (targeting: {self.target_industry})"


class ActionLog(models.Model):
    team_member = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="action_logs",
    )
    client = models.ForeignKey(
        Client,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="action_logs",
    )
    client_company = models.CharField(max_length=255, blank=True)
    client_email = models.EmailField(blank=True)
    campaign = models.ForeignKey(
        OutreachCampaign,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="action_logs",
    )
    outbound_email = models.ForeignKey(
        "OutboundEmail",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="action_logs",
    )
    notes = models.TextField(blank=True)
    emailed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-emailed_at"]

    def __str__(self):
        team_member_name = (
            self.team_member.get_full_name() or self.team_member.username
            if self.team_member
            else "Unknown"
        )
        company = self.client.company_name if self.client else self.client_company or "Unknown"
        return f"{team_member_name} -> {company} on {self.emailed_at:%Y-%m-%d %H:%M}"

    def save(self, *args, **kwargs):
        if self.client_id:
            self.client_company = self.client.company_name
            self.client_email = self.client.email
        super().save(*args, **kwargs)


class CampaignRun(models.Model):
    """Tracks the progress of a single outreach campaign run."""

    class RunStatus(models.TextChoices):
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    class Operation(models.TextChoices):
        INITIAL = "initial", "Initial outreach"
        FOLLOWUP = "followup", "Follow-up outreach"
        REPLY_SCAN = "reply_scan", "Reply scan"

    status = models.CharField(
        max_length=20, choices=RunStatus.choices, default=RunStatus.RUNNING
    )
    operation = models.CharField(
        max_length=20, choices=Operation.choices, default=Operation.INITIAL
    )
    triggered_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="campaign_runs",
    )
    campaign = models.ForeignKey(
        OutreachCampaign,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="runs",
    )
    total = models.PositiveIntegerField(default=0)
    processed = models.PositiveIntegerField(default=0)
    sent = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    fallback_count = models.PositiveIntegerField(default=0)
    current_company = models.CharField(max_length=255, blank=True)
    current_step = models.CharField(
        max_length=50, blank=True, help_text="researching / generating / sending"
    )
    log = models.JSONField(default=list, blank=True)
    error_message = models.TextField(blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]

    def __str__(self):
        return f"Run #{self.pk} — {self.status} ({self.processed}/{self.total})"


class EmailReply(models.Model):
    """Stores individual reply emails discovered via IMAP scanning."""

    client = models.ForeignKey(
        Client,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replies",
    )
    client_company = models.CharField(max_length=255, blank=True)
    client_email = models.EmailField(blank=True)
    outbound_email = models.ForeignKey(
        "OutboundEmail",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replies",
        help_text="Outgoing message this reply belongs to, when known.",
    )
    subject = models.CharField(max_length=500, blank=True)
    body = models.TextField()
    received_at = models.DateTimeField()
    sentiment = models.CharField(
        max_length=20,
        choices=Client.Sentiment.choices,
        default=Client.Sentiment.UNKNOWN,
    )
    sentiment_summary = models.TextField(
        blank=True, help_text="AI-generated sentiment explanation"
    )
    message_id = models.CharField(
        max_length=500, unique=True, help_text="Email Message-ID for deduplication"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-received_at"]

    def __str__(self):
        company = self.client.company_name if self.client else self.client_company or "Unknown"
        return f"Reply from {company} on {self.received_at:%Y-%m-%d %H:%M}"

    def save(self, *args, **kwargs):
        if self.client_id:
            self.client_company = self.client.company_name
            self.client_email = self.client.email
        super().save(*args, **kwargs)


class TeamMember(models.Model):
    """Profile extending the built-in User with a team role."""

    class Role(models.TextChoices):
        ADMIN = "Admin", "Admin"
        MEMBER = "Member", "Member"

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    role = models.CharField(max_length=10, choices=Role.choices, default=Role.MEMBER)
    sender_name = models.CharField(
        max_length=150,
        blank=True,
        help_text="Name shown in outbound outreach emails.",
    )
    sender_role = models.CharField(
        max_length=150,
        blank=True,
        help_text="Role/title shown in the email signature, e.g. B.Tech Computer Science Undergraduate.",
    )
    mailbox_email = models.EmailField(
        blank=True,
        help_text="Mailbox used for outbound email and IMAP reply scanning.",
    )
    mailbox_app_password = EncryptedTextField(
        blank=True,
        help_text="App password or mailbox password used for SMTP/IMAP.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["user__first_name", "user__last_name"]

    def __str__(self):
        return f"{self.user.get_full_name() or self.user.username} ({self.role})"

    @property
    def effective_sender_name(self):
        return self.sender_name or self.user.get_full_name() or self.user.username

    @property
    def effective_sender_role(self):
        return self.sender_role or "Internship Candidate"

    @property
    def effective_mailbox_email(self):
        return self.mailbox_email or self.user.email


class OutboundEmail(models.Model):
    """Durable audit and idempotency record for an outbound email attempt."""

    class GenerationMode(models.TextChoices):
        AI = "ai", "Gemini AI"
        CAMPAIGN_TEMPLATE = "campaign_template", "Campaign template"
        STATIC_TEMPLATE = "static_template", "Built-in template"
        FAILED = "failed", "Generation failed"

    class DeliveryStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        UNKNOWN = "unknown", "Delivery unknown"

    client = models.ForeignKey(
        Client,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="outbound_emails",
    )
    client_company = models.CharField(max_length=255, blank=True)
    client_email = models.EmailField(blank=True)
    campaign = models.ForeignKey(
        OutreachCampaign,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="outbound_emails",
    )
    campaign_run = models.ForeignKey(
        CampaignRun,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="outbound_emails",
    )
    team_member = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="outbound_emails",
    )
    recipient = models.EmailField()
    subject = models.CharField(max_length=998)
    body = models.TextField()
    message_id = models.CharField(max_length=500, unique=True)
    generation_mode = models.CharField(
        max_length=30, choices=GenerationMode.choices
    )
    generation_error = models.TextField(blank=True)
    status = models.CharField(
        max_length=20,
        choices=DeliveryStatus.choices,
        default=DeliveryStatus.PENDING,
    )
    followup_number = models.PositiveSmallIntegerField(null=True, blank=True)
    idempotency_key = models.CharField(max_length=255, unique=True)
    attempt_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["recipient", "-created_at"]),
            models.Index(fields=["status", "created_at"]),
        ]

    def __str__(self):
        return f"{self.recipient} - {self.subject} ({self.status})"

    def save(self, *args, **kwargs):
        if self.client_id:
            self.client_company = self.client.company_name
            self.client_email = self.client.email
        super().save(*args, **kwargs)


class LinkedInReachout(models.Model):
    """Manual log of LinkedIn outreach activity for a client."""

    class ReachoutType(models.TextChoices):
        CONNECTION_REQUEST = "Connection Request", "Connection Request"
        DIRECT_MESSAGE = "Direct Message", "Direct Message"
        INMAIL = "InMail", "InMail"
        FOLLOW_UP = "Follow-up", "Follow-up"
        OTHER = "Other", "Other"

    client = models.ForeignKey(
        Client,
        on_delete=models.CASCADE,
        related_name="linkedin_reachouts",
    )
    team_member = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="linkedin_reachouts",
    )
    reachout_type = models.CharField(
        max_length=30,
        choices=ReachoutType.choices,
        default=ReachoutType.DIRECT_MESSAGE,
    )
    notes = models.TextField(blank=True)
    happened_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-happened_at", "-created_at"]

    def __str__(self):
        member_name = (
            self.team_member.get_full_name() or self.team_member.username
            if self.team_member
            else "Unknown"
        )
        return (
            f"{member_name} -> {self.client.company_name} "
            f"[{self.reachout_type}] on {self.happened_at:%Y-%m-%d %H:%M}"
        )


class PromptTemplate(models.Model):
    """
    Persistent database storage for Prompt Studio instructions and templates.
    Ensures user-edited prompts survive server restarts, reloads, and code changes.
    """

    class Track(models.TextChoices):
        OPTIMA_SPONSORSHIP = "optima_sponsorship", "Optima Sponsorship"
        ACADEMIC = "academic", "Academic (Legacy)"
        INDUSTRY = "industry", "Industry (Legacy)"

    STAGE_CHOICES = [
        ("STAGE_0_INITIAL", "Stage 0: Initial Sponsorship Pitch"),
        ("STAGE_1_FOLLOWUP", "Stage 1: Follow-up 1 (3 Days)"),
        ("STAGE_2_FOLLOWUP", "Stage 2: Follow-up 2 (5 Days)"),
        ("STAGE_3_FOLLOWUP", "Stage 3: Follow-up 3 (9 Days)"),
    ]

    _STAGE_NAME_TO_INT = {
        "STAGE_0_INITIAL": 0,
        "STAGE_1_FOLLOWUP": 1,
        "STAGE_2_FOLLOWUP": 2,
        "STAGE_3_FOLLOWUP": 3,
        "0": 0,
        "1": 1,
        "2": 2,
        "3": 3,
        0: 0,
        1: 1,
        2: 2,
        3: 3,
        "initial_pitch": 0,
        "followup_1": 1,
        "followup_2": 2,
        "followup_3": 3,
    }

    track = models.CharField(
        max_length=30,
        choices=Track.choices,
        default=Track.OPTIMA_SPONSORSHIP,
        help_text="Unified prompt track: optima_sponsorship",
    )
    stage = models.PositiveSmallIntegerField(
        default=0,
        help_text="Stage: 0=Initial Pitch, 1=Follow-up 1, 2=Follow-up 2, 3=Follow-up 3",
    )
    slug = models.CharField(
        max_length=50,
        help_text="Unique key per track: initial_pitch, followup_1, followup_2, followup_3",
    )
    name = models.CharField(max_length=150, help_text="Human-readable template name")
    system_prompt = models.TextField(blank=True, help_text="System instructions and persona given to Gemini / Vertex AI")
    user_template = models.TextField(blank=True, help_text="Jinja / Django template structure for formatting the email")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def system_instruction(self) -> str:
        return self.system_prompt or ""

    @system_instruction.setter
    def system_instruction(self, value: str):
        self.system_prompt = value or ""

    @property
    def jinja_template(self) -> str:
        return self.user_template or ""

    @jinja_template.setter
    def jinja_template(self, value: str):
        self.user_template = value or ""

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            new_fields = set(update_fields)
            if "system_instruction" in new_fields:
                new_fields.remove("system_instruction")
                new_fields.add("system_prompt")
            if "jinja_template" in new_fields:
                new_fields.remove("jinja_template")
                new_fields.add("user_template")
            kwargs["update_fields"] = list(new_fields)
        super().save(*args, **kwargs)

    class Meta:
        unique_together = [("track", "slug")]
        ordering = ["track", "stage"]

    def __str__(self):
        return f"{self.track} - {self.slug} ({self.name})"

    @classmethod
    def get_default_prompts_for(cls, track: str = "optima_sponsorship", stage: int = 0) -> dict[str, str]:
        from . import prompt_registry as pr

        stage_int = int(stage) if stage is not None else 0
        sys_defaults = {
            0: pr.DEFAULT_OPTIMA_SYSTEM_PROMPT,
            1: pr.DEFAULT_OPTIMA_FOLLOWUP_1_SYSTEM,
            2: pr.DEFAULT_OPTIMA_FOLLOWUP_2_SYSTEM,
            3: pr.DEFAULT_OPTIMA_FOLLOWUP_3_SYSTEM,
        }
        usr_defaults = {
            0: pr.DEFAULT_OPTIMA_USER_TEMPLATE,
            1: pr.DEFAULT_OPTIMA_FOLLOWUP_1_USER,
            2: pr.DEFAULT_OPTIMA_FOLLOWUP_2_USER,
            3: pr.DEFAULT_OPTIMA_FOLLOWUP_3_USER,
        }

        return {
            "system_prompt": sys_defaults.get(stage_int, sys_defaults[0]),
            "user_template": usr_defaults.get(stage_int, usr_defaults[0]),
        }

    @classmethod
    def get_or_seed_template(cls, track: str = "optima_sponsorship", stage: int = 0) -> "PromptTemplate":
        # Unified Optima Sponsorship track — ignore legacy Academic/Industry splits
        norm_track = cls.Track.OPTIMA_SPONSORSHIP
        stage_int = int(stage) if stage is not None else 0
        slug_map = {
            0: "initial_pitch",
            1: "followup_1",
            2: "followup_2",
            3: "followup_3",
        }
        slug = slug_map.get(stage_int, f"stage_{stage_int}")
        name_map = {
            0: "Stage 0: Initial Sponsorship Pitch",
            1: "Stage 1: Follow-up 1 (3 Days)",
            2: "Stage 2: Follow-up 2 (5 Days)",
            3: "Stage 3: Follow-up 3 (9 Days)",
        }
        name = name_map.get(stage_int, f"Stage {stage_int}")

        defaults = cls.get_default_prompts_for(norm_track, stage_int)
        defaults["name"] = name
        defaults["stage"] = stage_int

        # DO NOT update if it already exists; preserve user edits permanently
        obj, created = cls.objects.get_or_create(
            track=norm_track,
            slug=slug,
            defaults=defaults,
        )
        return obj

    @classmethod
    def get_for_stage(cls, stage: str | int = "STAGE_0_INITIAL", track: str = "optima_sponsorship") -> "PromptTemplate":
        """
        Always fetches the latest saved prompt/template directly from the database without stale caching.
        Supports stage identifiers: 'STAGE_0_INITIAL', 'STAGE_1_FOLLOWUP', 'STAGE_2_FOLLOWUP', 'STAGE_3_FOLLOWUP',
        as well as integer values (0, 1, 2, 3) and slug strings ('initial_pitch', 'followup_1', etc.).
        """
        stage_key = stage
        if isinstance(stage_key, str) and stage_key.strip().upper() in cls._STAGE_NAME_TO_INT:
            stage_int = cls._STAGE_NAME_TO_INT[stage_key.strip().upper()]
        elif stage_key in cls._STAGE_NAME_TO_INT:
            stage_int = cls._STAGE_NAME_TO_INT[stage_key]
        else:
            try:
                stage_int = int(stage_key)
            except (ValueError, TypeError):
                stage_int = 0

        return cls.get_or_seed_template(track=cls.Track.OPTIMA_SPONSORSHIP, stage=stage_int)


OPTIMA_CORE_OVERVIEW = (
    "Optima is the annual Techno-Optimization Fest of the Department of Industrial & Systems Engineering, "
    "IIT Kharagpur (est. 1973). It brings together 1,000+ fest attendees and reaches 15,000+ campus students "
    "(80% aged 18–25) plus premier institutes (23 IITs, 21 IIMs, 31 NITs, XLRI, ISB), offering INR 10L+ in prizes, "
    "40+ social campaigns (16,000+ impressions), case competitions, hackathons, workshops, and on-campus brand showcases."
)

OPTIMA_SEED_SPONSORS = [
    {
        "title": "Optym",
        "tags": "supply chain, logistics, tech, software, optimization, enterprise, automobile, manufacturing",
        "summary": "Title Sponsor of Optima; partnered on core optimization branding across campus and national outreach.",
    },
    {
        "title": "Air India",
        "tags": "consumer, lifestyle, aviation, travel, automobile, fmcg, enterprise, major sponsor",
        "summary": "Major Sponsor of Optima; featured across flagship banners, auditoriums, and campus-wide campaigns reaching 15,000+ students.",
    },
    {
        "title": "Blue Yonder",
        "tags": "tech, software, ai, ml, supply chain, analytics, consulting, edtech",
        "summary": "Co-hosted the NLP.py competition on Unstop, drawing 186 teams, 24,092 views, and a 300+ audience finale in Kalidas Auditorium.",
    },
    {
        "title": "Tata Consultancy Services (TCS)",
        "tags": "tech, consulting, analytics, software, finance, fintech, edtech",
        "summary": "Presented the Optima Data Analytics Workshop, engaging hundreds of engineering and management students hands-on.",
    },
    {
        "title": "FlexSim",
        "tags": "software, simulation, manufacturing, industrial, automobile, edtech",
        "summary": "Major Sponsor and presenter of the Simulation Workshop for industrial and systems engineering talent.",
    },
    {
        "title": "Delhivery & Sabre",
        "tags": "logistics, supply chain, tech, ecommerce, fintech, travel",
        "summary": "Event Partners across Optima's national case challenges and campus standees.",
    },
    {
        "title": "GeeksforGeeks",
        "tags": "edtech, tech, software, coding, students",
        "summary": "Event Partner for Optima technical challenges, driving high engagement across 18–25 student demographics.",
    },
    {
        "title": "Owl Prints, Woman's Era & CampusVarta",
        "tags": "fmcg, food, entertainment, media, consumer, lifestyle, watches, apparel",
        "summary": "Merchandise and Media Partners driving youth brand visibility, giveaways, and campus buzz.",
    },
]


class CandidateProfile(models.Model):
    """
    Persistent database storage for Optima Fest Identity, Sender Profile,
    Sponsorship Brochure Drive URL, and Past Associations.
    Guarantees user edits never get wiped on server reload or code changes.
    """

    candidate_name = models.CharField(max_length=150, default="", blank=True)
    sender_designation = models.CharField(
        max_length=150,
        default="Core Team | Sponsorship & Marketing",
        blank=True,
        help_text="Sender designation at Optima, e.g. Core Team | Sponsorship & Marketing.",
    )
    fest_edition = models.CharField(
        max_length=50,
        default="Optima 2027",
        blank=True,
        help_text="Current Optima fest edition, e.g. Optima 2027.",
    )
    department = models.CharField(
        max_length=200, default="Department of Industrial & Systems Engineering", blank=True
    )
    institution = models.CharField(
        max_length=200, default="IIT Kharagpur", blank=True
    )
    cgpa = models.CharField(
        max_length=20, default="", blank=True, help_text="Legacy field (unused in Optima mode)."
    )
    candidate_role = models.CharField(
        max_length=150, default="Core Team | Sponsorship & Marketing", blank=True
    )
    candidate_title = models.CharField(
        max_length=150, default="Core Team | Sponsorship & Marketing", blank=True
    )
    core_bio = models.TextField(
        blank=True,
        default=OPTIMA_CORE_OVERVIEW,
        help_text="Optima Fest Core Overview (~60 words) injected into sponsorship outreach.",
    )
    cv_drive_url = models.URLField(
        max_length=500,
        blank=True,
        default="https://drive.google.com/file/d/your-brochure-id/view?usp=sharing",
        help_text="Google Drive link for the Optima Sponsorship Brochure PDF.",
    )
    linkedin_url = models.URLField(
        max_length=500,
        blank=True,
        default="",
    )
    cv_attachment_path = models.CharField(
        max_length=500,
        default="media/cache/brochure_cached.pdf",
        blank=True,
    )
    target_research_domains = models.TextField(
        blank=True,
        default="Automobile, FMCG, Food & Beverage, EdTech, Entertainment & Media, Tech & Software, Supply Chain & Logistics, Finance & FinTech, Consulting & Analytics, Consumer & Lifestyle, Manufacturing & Industrial",
        help_text="Target corporate sponsor sectors and partnership domains.",
    )
    target_exclusion_criteria = models.TextField(
        blank=True,
        default="Unrelated personal blogs, non-corporate individual accounts, spam domains",
        help_text="Industries or entity types to exclude from sponsorship outreach.",
    )
    email = models.EmailField(blank=True, null=True)
    phone = models.CharField(max_length=50, blank=True, null=True)
    website = models.URLField(max_length=500, blank=True, null=True, default="https://optima.org.in/")
    past_projects_summary = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.candidate_name} — {self.fest_edition} ({self.sender_designation or self.candidate_title})"

    @property
    def full_name(self):
        return self.candidate_name

    @full_name.setter
    def full_name(self, value):
        self.candidate_name = value

    @property
    def sender_name(self):
        return self.candidate_name

    @sender_name.setter
    def sender_name(self, value):
        self.candidate_name = value

    @property
    def sender_email(self):
        return self.email or ""

    @sender_email.setter
    def sender_email(self, value):
        self.email = value or None

    @property
    def sender_phone(self):
        return self.phone or ""

    @sender_phone.setter
    def sender_phone(self, value):
        self.phone = value or None

    @property
    def brochure_drive_url(self):
        return self.cv_drive_url

    @brochure_drive_url.setter
    def brochure_drive_url(self, value):
        self.cv_drive_url = value or ""

    @property
    def target_sponsor_criteria(self):
        return self.target_research_domains

    @target_sponsor_criteria.setter
    def target_sponsor_criteria(self, value):
        self.target_research_domains = value or ""

    def to_dict(self):
        designation = (self.sender_designation or self.candidate_title or "Core Team | Sponsorship & Marketing").strip()
        edition = (self.fest_edition or "Optima 2027").strip()
        active_snippets = self.snippets.filter(is_active=True).order_by("order", "id")
        return {
            "sender_name": self.candidate_name,
            "candidate_name": self.candidate_name,
            "full_name": self.candidate_name,
            "sender_designation": designation,
            "candidate_role": designation,
            "candidate_title": designation,
            "fest_edition": edition,
            "department": self.department,
            "institution": self.institution,
            "cgpa": self.cgpa,
            "core_bio": self.core_bio,
            "brochure_drive_url": self.cv_drive_url,
            "cv_drive_url": self.cv_drive_url,
            "linkedin_url": self.linkedin_url,
            "website": self.website or "https://optima.org.in/",
            "sender_email": self.email or "",
            "email": self.email or "",
            "sender_phone": self.phone or "",
            "phone": self.phone or "",
            "cv_attachment_path": self.cv_attachment_path,
            "target_sponsor_criteria": self.target_research_domains,
            "target_research_domains": self.target_research_domains,
            "target_exclusion_criteria": self.target_exclusion_criteria,
            "past_projects_summary": self.past_projects_summary or "",
            "snippets": [s.to_dict() for s in active_snippets],
        }

    @classmethod
    def seed_optima_defaults(cls, profile: "CandidateProfile | None" = None) -> "CandidateProfile":
        """
        Non-destructively ensures the active profile carries Optima Fest Identity
        and the 8 verified Past Sponsor proof points. Legacy CV snippets are
        deactivated (is_active=False) rather than deleted.
        """
        if profile is None:
            profile = cls.get_active_profile()

        changed = False
        if not profile.fest_edition:
            profile.fest_edition = "Optima 2027"
            changed = True
        if not profile.sender_designation or profile.sender_designation in {
            "Undergraduate Researcher",
            "Industrial & Systems Engineering Student",
        }:
            profile.sender_designation = "Core Team | Sponsorship & Marketing"
            profile.candidate_title = profile.sender_designation
            profile.candidate_role = profile.sender_designation
            changed = True
        if not profile.core_bio or "B.Tech undergraduate" in profile.core_bio or "CGPA" in profile.core_bio:
            profile.core_bio = OPTIMA_CORE_OVERVIEW
            changed = True
        if not profile.website:
            profile.website = "https://optima.org.in/"
            changed = True
        if changed:
            profile.save()

        optima_titles = {s["title"] for s in OPTIMA_SEED_SPONSORS}
        # Deactivate legacy CV snippets non-destructively if no Optima sponsors exist yet
        existing_optima_count = profile.snippets.filter(title__in=optima_titles, is_active=True).count()
        if existing_optima_count == 0:
            profile.snippets.exclude(title__in=optima_titles).update(is_active=False)
            for idx, sponsor in enumerate(OPTIMA_SEED_SPONSORS):
                ProjectSnippet.objects.get_or_create(
                    profile=profile,
                    title=sponsor["title"],
                    defaults={
                        "tags": sponsor["tags"],
                        "summary": sponsor["summary"],
                        "order": idx,
                        "is_active": True,
                    },
                )
        return profile

    @classmethod
    def get_active_profile(cls) -> "CandidateProfile":
        """
        Always fetches the persistent singleton profile directly from DB.
        Fetches the first existing record, or creates record ID=1 with Optima defaults.
        """
        profile = cls.objects.first()
        if profile is not None:
            return profile

        profile, created = cls.objects.get_or_create(
            id=1,
            defaults={
                "candidate_name": "",
                "sender_designation": "Core Team | Sponsorship & Marketing",
                "fest_edition": "Optima 2027",
                "department": "Department of Industrial & Systems Engineering",
                "institution": "IIT Kharagpur",
                "candidate_role": "Core Team | Sponsorship & Marketing",
                "candidate_title": "Core Team | Sponsorship & Marketing",
                "core_bio": OPTIMA_CORE_OVERVIEW,
                "cv_drive_url": "",
                "linkedin_url": "",
                "website": "https://optima.org.in/",
                "cv_attachment_path": "media/cache/brochure_cached.pdf",
            },
        )
        if created:
            for idx, sponsor in enumerate(OPTIMA_SEED_SPONSORS):
                ProjectSnippet.objects.create(
                    profile=profile,
                    title=sponsor["title"],
                    tags=sponsor["tags"],
                    summary=sponsor["summary"],
                    order=idx,
                    is_active=True,
                )
        return profile


class ProjectSnippet(models.Model):
    """
    Modular Past Sponsor / Association proof point card belonging to CandidateProfile.
    """

    profile = models.ForeignKey(
        CandidateProfile,
        on_delete=models.CASCADE,
        related_name="snippets",
    )
    title = models.CharField(max_length=255)
    tags = models.CharField(max_length=255, blank=True, help_text="Comma-separated industry/domain tags")
    summary = models.TextField(blank=True)
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(
        default=True,
        help_text="Active past sponsor / association card shown in context engine.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.title

    def to_dict(self):
        return {
            "title": self.title,
            "tags": [t.strip() for t in self.tags.split(",") if t.strip()],
            "summary": self.summary,
        }


# Aliases for Profile / UserProfile references across the application
Profile = CandidateProfile
UserProfile = CandidateProfile
Target = Client
RelevanceStatus = Client.RelevanceStatus


