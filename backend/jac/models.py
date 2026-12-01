from datetime import date
from typing import TYPE_CHECKING
from uuid import uuid4

from django.conf import settings
from django.contrib.postgres.aggregates import JSONBAgg
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Count, OuterRef, Subquery, UniqueConstraint, Value
from django.db.models.functions import Coalesce, JSONObject
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from lukehirsch.managers import SystemScopedManager
from lukehirsch.storage import PrivateStorage

# The longest link a posting or an application keeps (the ad, the portal).
URL_CHARS = 500


def _spans_subquery(related_model):
    """Subquery returning, for the outer Skill row, a JSON list of `{started, ended}` of every
    `related_model` row (Job, Project or Education) that links the skill and has a start. Read
    through the M2M's own table, which joins each entry once. Used by `SkillManager` below."""
    entry = related_model._meta.model_name
    return Subquery(
        related_model.skills.through.objects.filter(
            skill=OuterRef("pk"), **{f"{entry}__started__isnull": False}
        )
        .order_by()
        .values("skill")
        .annotate(
            spans=JSONBAgg(
                JSONObject(started=f"{entry}__started", ended=f"{entry}__ended")
            )
        )
        .values("spans")
    )


# What `SkillManager` annotates: the spans of the jobs, projects and educations that link the
# skill. A certification is a date, not a span: it adds no years.
_SPAN_ANNOTATIONS = ("_job_spans", "_project_spans", "_education_spans")


class SkillManager(models.Manager):
    """Default Skill manager. Annotates every queryset with the spans of the entries that link
    the skill, so `Skill.years_of_experience` resolves without per-row queries: important for
    list endpoints, where serializing N skills would otherwise issue 3N extra queries.
    """

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .annotate(
                _job_spans=_spans_subquery(Job),
                _project_spans=_spans_subquery(Project),
                _education_spans=_spans_subquery(Education),
            )
        )


def days_of_use(first_used, spans, today) -> int | None:
    """Days a skill was in use: the union of its linked entries' spans, each from `started` to
    `ended` (or today), overlaps counted once.

    `first_used` says when the user picked it up. Nothing before it counts (a job that started
    earlier didn't use the skill from its first day), and the time from it to the first linked
    entry counts as use (to today, when nothing is linked). None when there's nothing to count:
    no link and no `first_used`, or only ones that start in the future.
    """
    kept = []
    for started, ended in spans:
        end = min(ended or today, today)
        start = max(started, first_used) if first_used else started
        if start <= end:
            kept.append((start, end))
    if first_used and first_used <= today:
        kept.append((first_used, min((s for s, _ in kept), default=today)))
    if not kept:
        return None
    days, reach = 0, None
    for start, end in sorted(kept):
        if reach is None or start > reach:
            days += (end - start).days
            reach = end
        elif end > reach:
            days += (end - reach).days
            reach = end
    return days


class Mode(models.TextChoices):
    """How a generation selects/writes — the strategy axis; the run's executor
    (provider + model) is the machine axis. `standard` = instruct-labelled
    selection + polish-licence writer, every executor. `high` = holistic
    conversational selection + compose-licence writer (sees the posting, always
    audited) — commercial-only; the serializer rejects it on HirschAI. `manual`
    never enters the pipeline (the user hand-curates; CVFilter's manual branch
    keeps even a buggy caller at zero LLM/embed calls). THIS is the canonical
    list — nothing else hardcodes it."""

    manual = "manual", _("No AI")
    standard = "standard", _("Standard")
    high = "high", _("High")


def normalize_mode(value: str | None) -> str:
    """Coerce any input to a valid `Mode`. Blank/unknown/legacy -> `standard`
    (the AI default; the SPA offers `manual` itself when nothing is reachable)."""
    return str(value) if value in Mode.values else Mode.standard


class TransitionError(ValueError):
    """Raised when an illegal `JobApplication` status transition is attempted."""


class DomainManager(SystemScopedManager):
    """Domain manager — system-default scoping, see `SystemScopedManager`."""


def _layout_template_path(instance, filename):
    """Always `<uuid>.json`, whatever the upload was called: /media/ is public and nginx picks
    the Content-Type from the extension, so a client-chosen name (`x.html`) must never land."""
    return f"application_layouts/{uuid4().hex}.json"


class ApplicationLayout(models.Model):
    """Render layout for a `JobApplication` (page geometry, fonts, section order).

    `template` holds a declarative JSON spec consumed by the frontend react-pdf
    renderer. Rows owned by the system user are shared read-only defaults
    (same pattern as `Domain`); users add their own on top.
    """

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="layouts"
    )
    name = models.CharField(max_length=50)
    template = models.FileField(upload_to=_layout_template_path, blank=True)

    if TYPE_CHECKING:
        objects: SystemScopedManager
    else:
        objects = SystemScopedManager()

    class Meta:
        ordering = ["name"]
        constraints = [UniqueConstraint("user", "name", name="unique_layout_per_user")]

    def __str__(self):
        return self.name


def default_application_layout():
    """Pk of the system "default" layout, creating the sentinel user + row if missing.

    Doubles as the `JobApplication.layout` field default and the SET_DEFAULT target
    when a user deletes one of their own layouts.
    """
    from django.contrib.auth.models import User

    system, _ = User.objects.get_or_create(
        username=settings.SYSTEM_USER_USERNAME, defaults={"is_active": False}
    )
    layout, _ = ApplicationLayout.objects.get_or_create(user=system, name="default")
    return layout.pk


class Domain(models.Model):
    """Tagging taxonomy shared across all CvEntry types. Rows owned by the
    `SYSTEM_USER_USERNAME` user are read-only defaults visible to everyone;
    all other rows are user-owned and only visible to their owner.
    """

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="domains"
    )
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)

    if TYPE_CHECKING:
        objects: DomainManager
    else:
        objects = DomainManager()

    class Meta:
        verbose_name = "Domain / Industry"
        verbose_name_plural = "Domains / Industries"
        constraints = [UniqueConstraint("user", "name", name="unique_domain_per_user")]

    def __str__(self):
        return self.name

    def merge_into(self, target: "Domain") -> None:
        """Give the owner's entries tagged with this domain `target` instead, then delete this
        one. Through the M2M tables, so it's one read and one insert per relation however many
        entries there are; an entry that already had both keeps one link (the through table's
        unique pair, `ignore_conflicts`). Raises DoesNotExist when either one is gone by the
        time both are locked."""
        with transaction.atomic():
            # Locked in pk order: a merge the other way round from a second tab waits here
            # instead of deadlocking, then finds its source gone.
            locked = (
                Domain.objects.select_for_update()
                .filter(pk__in=[self.pk, target.pk])
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            if set(locked) != {self.pk, target.pk}:
                raise Domain.DoesNotExist
            for through, entry, domain in domain_links():
                tagged = through.objects.filter(
                    **{domain: self, f"{entry}__user": self.user_id}
                ).values_list(f"{entry}_id", flat=True)
                through.objects.bulk_create(
                    [
                        through(**{f"{entry}_id": pk, f"{domain}_id": target.pk})
                        for pk in tagged
                    ],
                    ignore_conflicts=True,
                )
            self.delete()


def domain_links() -> list[tuple[type[models.Model], str, str]]:
    """Every M2M that tags with a Domain, as (through model, entry field, domain field): the five
    career entry types and spa's portfolio blocks. Read off the model, so a merge or a count can't
    miss a relation that a model gains later."""
    return [
        (rel.through, rel.field.m2m_field_name(), rel.field.m2m_reverse_field_name())
        for rel in Domain._meta.related_objects
        if rel.many_to_many
    ]


def domain_uses(user):
    """How many of `user`'s entries carry the outer Domain, over every relation in
    `domain_links`. A count per relation, summed: one Count across all of them would join them
    together and multiply."""
    total = Value(0)
    for through, entry, domain in domain_links():
        tagged = (
            through.objects.filter(**{domain: OuterRef("pk"), f"{entry}__user": user})
            .order_by()
            .values(domain)
            .annotate(n=Count("pk"))
            .values("n")
        )
        total = total + Coalesce(Subquery(tagged), 0)
    return total


class Location(models.Model):
    """Reusable geo-reference attached to jobs, projects, and education entries."""

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="locations"
    )
    city = models.CharField(max_length=100)
    country = models.CharField(max_length=100, null=True, blank=True)
    street = models.CharField(max_length=100, null=True, blank=True)
    zip = models.CharField(max_length=20, null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    latitude = models.FloatField(null=True, blank=True)


class CvEntry(models.Model):
    """Abstract base for all user-scoped career entries.

    Every concrete entry carries a user FK, description, and audit timestamps.
    Subclasses add their own domain-specific fields.
    """

    # Max entries of this concrete type a user may flag as `favourite`. Favourites get a
    # small ranking nudge in the CV pipeline (see `CVFilter._FAVOURITE_BONUS` in cv.py); the
    # cap keeps that influence deliberate. Override per subclass; None = unlimited.
    FAVOURITE_LIMIT: int | None = None

    class Meta:
        abstract = True

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="%(class)s_entries"
    )
    favourite = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    description = models.TextField(blank=True)

    @classmethod
    def favourite_count(cls, user, exclude_pk=None) -> int:
        """How many of `user`'s entries of this type are flagged favourite.

        `exclude_pk` drops the row being edited so an update doesn't count itself.
        """
        qs = cls._default_manager.filter(user=user, favourite=True)
        if exclude_pk is not None:
            qs = qs.exclude(pk=exclude_pk)
        return qs.count()

    def clean(self):
        """Enforce the per-type favourite cap. The API enforces the same rule via
        `FavouriteLimitMixin` (DRF doesn't call `full_clean`); this keeps admin/forms honest.
        """
        super().clean()
        if (
            self.favourite
            and self.FAVOURITE_LIMIT is not None
            and self.user.id is not None
            and self.favourite_count(self.user.id, exclude_pk=self.pk)
            >= self.FAVOURITE_LIMIT
        ):
            raise ValidationError(
                {
                    "favourite": (
                        f"You can mark at most {self.FAVOURITE_LIMIT} "
                        f"{self._meta.verbose_name_plural} as favourite."
                    )
                }
            )


class Education(CvEntry):
    """Degree or formal study period."""

    FAVOURITE_LIMIT = 2

    class DegreeLevel(models.IntegerChoices):
        """What this entry EARNED — not what it aimed at. Ordered, so "highest" is a max()
        and not a lookup table; that ordering is what makes the force-keep computable. A
        study period that ended without a qualification is `none`, and the level it was
        aiming at stays in the free-text `degree` / `field_of_study`."""

        none = 0, _("No degree")
        secondary = 1, _("Abitur / High School")
        vocational = 2, _("Vocational / Ausbildung")
        bachelor = 3, _("Bachelor")
        master = 4, _("Master / Diplom / Magister / Staatsexamen")
        doctorate = 5, _("Doctorate")

    location = models.ForeignKey(
        Location, on_delete=models.SET_NULL, null=True, blank=True
    )
    institution = models.CharField(max_length=200)
    field_of_study = models.CharField(max_length=200, blank=True)
    started = models.DateField()
    ended = models.DateField(null=True, blank=True)
    degree = models.CharField(max_length=100, null=True, blank=True)
    degree_level = models.PositiveSmallIntegerField(
        choices=DegreeLevel, default=DegreeLevel.none
    )
    # `grade` is display data and stays that way: leaving a mediocre grade off the CV
    # must not change what the entry IS.
    grade = models.CharField(max_length=50, null=True, blank=True)
    skills = models.ManyToManyField("Skill", blank=True)
    domains = models.ManyToManyField(Domain, blank=True)

    @property
    def is_degree(self) -> bool:
        return self.degree_level > self.DegreeLevel.none


class Certification(CvEntry):
    """Externally issued credential (certificate, licence, course completion)."""

    FAVOURITE_LIMIT = 3

    name = models.CharField(max_length=200)
    issuer = models.CharField(max_length=200)
    issued_on = models.DateField(null=True, blank=True)
    expires_on = models.DateField(null=True, blank=True)
    credential_id = models.CharField(max_length=200, blank=True)
    url = models.URLField(blank=True)
    skills = models.ManyToManyField("Skill", blank=True, related_name="certifications")
    domains = models.ManyToManyField(Domain, blank=True)


class Skill(CvEntry):
    """A single technical, soft, or domain skill with a self-assessed proficiency."""

    FAVOURITE_LIMIT = 10

    class Proficiency_Choices(models.TextChoices):
        beginner = "beginner", _("Beginner")
        intermediate = "intermediate", _("Intermediate")
        advanced = "advanced", _("Advanced")
        expert = "expert", _("Expert")

    class Category(models.TextChoices):
        technical = "technical", _("Technical")
        soft = "soft", _("Soft")
        domain = "domain", _("Domain / Industry")
        other = "other", _("Other")

    name = models.CharField(max_length=200)
    proficiency = models.CharField(
        max_length=12,
        choices=Proficiency_Choices,
        default=Proficiency_Choices.intermediate,
    )
    category = models.CharField(
        max_length=10,
        choices=Category,
        default=Category.technical,
    )
    domains = models.ManyToManyField(Domain, blank=True)
    first_used = models.DateField(null=True, blank=True)
    related_skills = models.ManyToManyField("self", blank=True)
    builds_on = models.ManyToManyField(
        "self",
        symmetrical=False,
        related_name="enables",
        blank=True,
    )
    years_of_experience_override = models.IntegerField(null=True, blank=True)
    # The certifications that back this skill are `certifications`: the reverse of
    # `Certification.skills`, the one link between the two.

    objects = SkillManager()

    @property
    def years_of_experience(self) -> int | None:
        """Whole years of use, as `days_of_use` counts them from `first_used` and the spans of
        the jobs, projects and educations that link the skill. The user's own
        `years_of_experience_override` wins over both.

        The spans are precomputed by `SkillManager`, so reading this property issues zero
        extra queries, *provided* the instance came from `Skill.objects.…`. A freshly-created
        Skill (one you just `.create()`'d in the same scope) won't carry the annotations yet;
        refetch via `Skill.objects.get(pk=skill.pk)` if you need them.
        """
        if self.years_of_experience_override is not None:
            return self.years_of_experience_override
        spans = [
            (
                date.fromisoformat(span["started"]),
                date.fromisoformat(span["ended"]) if span["ended"] else None,
            )
            for name in _SPAN_ANNOTATIONS
            for span in getattr(self, name, None) or []
        ]
        days = days_of_use(self.first_used, spans, timezone.localdate())
        return None if days is None else days // 365


class Job(CvEntry):
    """Employment or contract position."""

    FAVOURITE_LIMIT = 4

    class job_type_choices(models.TextChoices):
        full_time = "ft", _("Full-time")
        part_time = "pt", _("Part-time")
        contract = "ct", _("Contract")
        freelance = "fl", _("Freelance")
        internship = "in", _("Internship")
        volunteer = "vl", _("Volunteer")

    title = models.CharField(max_length=200)
    company = models.CharField(max_length=200)
    location = models.ForeignKey(
        Location, on_delete=models.SET_NULL, null=True, blank=True
    )
    job_type = models.CharField(
        max_length=10, choices=job_type_choices, default=job_type_choices.full_time
    )
    skills = models.ManyToManyField(Skill, blank=True)
    domains = models.ManyToManyField(Domain, blank=True)
    started = models.DateField()
    ended = models.DateField(null=True, blank=True)
    url = models.URLField(blank=True)


class Project(CvEntry):
    """Personal or professional project, side project, or open-source contribution."""

    FAVOURITE_LIMIT = 3

    name = models.CharField(max_length=200)
    skills = models.ManyToManyField(Skill, blank=True)
    domains = models.ManyToManyField(Domain, blank=True)
    job = models.ForeignKey(
        Job,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="projects",
    )
    location = models.ForeignKey(
        Location, on_delete=models.SET_NULL, null=True, blank=True
    )
    started = models.DateField(null=True, blank=True)
    ended = models.DateField(null=True, blank=True)
    url = models.URLField(blank=True)


class Language(CvEntry):
    """A spoken or written language with self-assessed fluency."""

    FAVOURITE_LIMIT = 3

    class Fluency(models.TextChoices):
        native = "native", _("Native")
        fluent = "fluent", _("Fluent")
        professional = "professional", _("Professional working proficiency")
        conversational = "conversational", _("Conversational")
        basic = "basic", _("Basic")

    name = models.CharField(max_length=100)
    fluency = models.CharField(max_length=16, choices=Fluency, default=Fluency.basic)
    certification = models.ForeignKey(
        Certification, null=True, blank=True, on_delete=models.SET_NULL
    )


class JobPosting(models.Model):
    """A job posting the user is tailoring an application to.

    Owns the raw posting text plus the role title and detected language. Parent for the
    extracted recipient address (`JobPostAddress`, 1:1) and — later — the generated CV and
    cover letter (roadmap items #2/#3). User-scoped like every other JAC record.
    """

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="job_postings"
    )
    title = models.CharField(max_length=200, blank=True)
    posting_text = models.TextField()
    # ISO-639-1 code of the posting language (e.g. "en", "de"); drives salutation/subject and
    # the weave-prompt language hint. Best-effort from AddressExtract; defaults to English.
    language = models.CharField(max_length=8, default="en")
    # Job boards hand out links well over Django's default 200 (tracking parameters).
    source_url = models.URLField(max_length=URL_CHARS, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Soft-delete: postings are never hard-deleted (applications hang off them);
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.title or 'Posting'} ({self.created_at:%Y-%m-%d})"


class JobPostAddress(models.Model):
    """Employer contact block extracted from a job posting.

    Every field is `blank=True` — extraction is lossy and a posting rarely states all of them;
    the cover-letter renderer simply omits empty lines. `email`/`phone` are captured for later
    application-sending / tracking.
    """

    job_posting = models.OneToOneField(
        JobPosting, on_delete=models.CASCADE, related_name="address"
    )
    company = models.CharField(max_length=200, blank=True)
    contact_name = models.CharField(max_length=200, blank=True)
    street = models.CharField(max_length=200, blank=True)
    address_line2 = models.CharField(max_length=200, blank=True)
    zip = models.CharField(max_length=20, blank=True)
    city = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)

    def __str__(self) -> str:
        return self.company or f"Address for posting {self.job_posting.pk}"


class JobApplication(models.Model):
    """The user-facing application for a posting.

    Holds the (editable) tailored CV JSON + cover-letter text and the chosen render layout.
    Generation runs attach to it (`runs` reverse); a finished run auto-fills
    `cv_content`/`cover_letter` only while both are still empty — after that the user applies
    a run's result explicitly (a PATCH from the SPA), so re-runs never clobber edits.
    """

    class StatusChoices(models.TextChoices):
        draft = "draft", _("Draft")
        approved = "approved", _("Approved")
        sent = "sent", _("Sent")
        follow_up_sent = "follow_up", _("Follow-up sent")
        response = "response", _("Response from Posting")
        inactive = "inactive", _("Inactive")

    class DeliveryMethod(models.TextChoices):
        email = "email", _("Email")
        manual = "manual", _("Manual / download")

    class ResponseOutcome(models.TextChoices):
        interview = "interview", _("Interview")
        offer = "offer", _("Offer")
        rejected = "rejected", _("Rejected")
        other = "other", _("Other")

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="job_applications"
    )
    posting = models.ForeignKey(
        JobPosting, on_delete=models.CASCADE, related_name="applications"
    )
    cv_content = models.JSONField(default=dict, blank=True)
    cover_letter = models.TextField(blank=True)
    letter_meta = models.JSONField(default=dict, blank=True)
    pinned_entries = models.JSONField(default=list, blank=True)
    # Sections the user switched off for THIS application (["certifications", …]).
    # Not "everything deselected": a section that is off releases its slice of the
    # layout's entry budget to the sections that stay, and never reaches the export —
    # including the machine-readable layer, because it was cut on purpose, not for space.
    sections_off = models.JSONField(default=list, blank=True)
    # Ordered list of CvAttachment ids to append to this application's export (the user's
    # per-application pick from their reusable attachment library). Ownership validated on write.
    attachments = models.JSONField(default=list, blank=True)
    layout = models.ForeignKey(
        ApplicationLayout,
        on_delete=models.SET_DEFAULT,
        default=default_application_layout,
        related_name="applications",
    )
    status = models.CharField(
        max_length=12, choices=StatusChoices.choices, default=StatusChoices.draft
    )
    deadline = models.DateField(null=True, blank=True)
    delivery_method = models.CharField(
        max_length=8, choices=DeliveryMethod.choices, blank=True
    )
    response_outcome = models.CharField(
        max_length=12, choices=ResponseOutcome.choices, blank=True
    )
    notes = models.TextField(blank=True)
    # The portfolio link + QR on this application's exports: None follows the owner's
    # `profile.portfolio_link_by_default`, True/False is this application's own choice.
    include_portfolio_link = models.BooleanField(null=True, blank=True, default=None)
    # How well the user fits the posting, 1 (hardly) to 5 (every must-have and more), or None
    # while nobody rated it. Claude rates it through the connector when asked; the user can too.
    fit = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    # Where the application goes, for the user sending it by hand: the portal or form
    # (`apply_url`), and what the ad asks for on the way (`apply_note`: a reference number, "one
    # PDF", "by email only"). The recipient's address stays on the posting (`address.email`).
    # `email_body` is the whole mail to paste or open in a mail app: salutation to signature,
    # unlike the letter body, which jac frames. Claude fills all three; the user can edit them.
    # db_default: a rollback runs the previous image, whose inserts leave the columns out.
    apply_url = models.URLField(
        max_length=URL_CHARS, blank=True, default="", db_default=""
    )
    apply_note = models.TextField(blank=True, default="", db_default="")
    email_body = models.TextField(blank=True, default="", db_default="")
    # The user's own salary note for this posting: the number to ask for and what it rests on
    # (the ad's range, a tariff group, the market). Internal: no export or preview prints it.
    salary_note = models.TextField(blank=True, default="", db_default="")
    sent_by_system = models.BooleanField(default=False)
    approved_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    responded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Application for {self.posting.title or 'posting'} ({self.status})"

    @property
    def portfolio_link_on(self) -> bool:
        """Whether the exports carry the portfolio link: this application's choice, else the
        owner's default (off)."""
        if self.include_portfolio_link is not None:
            return self.include_portfolio_link
        profile = getattr(self.user, "profile", None)
        return bool(profile and profile.portfolio_link_by_default)

    def clean(self) -> None:
        if (
            self.posting_id is not None  # type: ignore[attr-defined]
            and not self.posting.active
        ):
            self.status = self.StatusChoices.inactive
        return super().clean()

    TRANSITIONS: dict[str, set[str]] = {
        StatusChoices.draft: {StatusChoices.approved, StatusChoices.inactive},
        StatusChoices.approved: {
            StatusChoices.draft,
            StatusChoices.sent,
            StatusChoices.inactive,
        },
        StatusChoices.sent: {
            StatusChoices.follow_up_sent,
            StatusChoices.response,
            StatusChoices.inactive,
        },
        StatusChoices.follow_up_sent: {
            StatusChoices.response,
            StatusChoices.inactive,
        },
        StatusChoices.response: {StatusChoices.inactive},
        StatusChoices.inactive: {StatusChoices.draft},
    }

    def can_transition(self, to: str) -> bool:
        return to in self.TRANSITIONS.get(self.status, set())

    def apply_transition(
        self,
        to: str,
        *,
        delivery_method: str = "",
        response_outcome: str = "",
        note: str = "",
    ) -> None:
        """Validate + perform a status move, stamping the relevant side-effect fields.

        Raises `TransitionError` for an unknown target, an illegal move, or an unknown
        delivery-method / outcome value. Does **not** save — the caller persists, so a rejected
        move leaves both the instance and the DB row untouched.
        """
        if to not in self.StatusChoices.values:
            raise TransitionError(f"Unknown status {to!r}.")
        if not self.can_transition(to):
            raise TransitionError(
                f"Cannot move an application from {self.status!r} to {to!r}."
            )
        now = timezone.now()
        if to == self.StatusChoices.approved:
            self.approved_at = now
        elif to == self.StatusChoices.sent:
            if delivery_method:
                if delivery_method not in self.DeliveryMethod.values:
                    raise TransitionError(
                        f"Unknown delivery method {delivery_method!r}."
                    )
                self.delivery_method = delivery_method
            self.sent_at = now
        elif to == self.StatusChoices.response:
            if response_outcome:
                if response_outcome not in self.ResponseOutcome.values:
                    raise TransitionError(
                        f"Unknown response outcome {response_outcome!r}."
                    )
                self.response_outcome = response_outcome
            if note:
                self.notes = note
            self.responded_at = now
        self.status = to


class GenerationRun(models.Model):
    """One async CV + cover-letter generation. The view persists it `pending` and enqueues the
    Celery task (`jac.tasks.generate_run`), which streams progress over the `gen_<pk>` channel
    group and writes the final `result`. The SPA subscribes by WebSocket; a REST GET rehydrates
    the snapshot on refresh.
    """

    class Status(models.TextChoices):
        pending = "pending", _("Pending")
        running = "running", _("Running")
        done = "done", _("Done")
        failed = "failed", _("Failed")

    # A user's cancel is stored as `failed` with exactly this error; health reports leave it out.
    CANCELLED_ERROR = "cancelled by user"

    job_application = models.ForeignKey(
        JobApplication, on_delete=models.CASCADE, related_name="runs"
    )
    mode = models.CharField(max_length=20, choices=Mode.choices, default=Mode.standard)
    provider = models.CharField(max_length=32, default="ollama")
    model = models.CharField(max_length=100, blank=True)
    params = models.JSONField(default=dict, blank=True)

    # letter parameters overwriting from profile
    letter_tone = models.CharField(max_length=16, blank=True)
    letter_focus = models.CharField(max_length=16, blank=True)

    # CV scoping (all optional; map onto CV.__init__).
    domains = models.JSONField(default=list, blank=True)  # list[str] domain names
    started = models.DateField(null=True, blank=True)
    ended = models.DateField(null=True, blank=True)
    min_skill_proficiency = models.CharField(max_length=12, blank=True)

    # Lifecycle.
    status = models.CharField(
        max_length=12, choices=Status.choices, default=Status.pending
    )
    task_id = models.CharField(
        max_length=64, blank=True
    )  # Celery task id — lets cancel() revoke the queued/running task
    attempts = models.PositiveSmallIntegerField(
        default=0
    )  # times a worker claimed it: redelivery after a crash counts, a crash loop ends
    stage = models.CharField(
        max_length=80, blank=True
    )  # last human-readable progress label
    result = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True)
    notified_at = models.DateTimeField(
        null=True, blank=True
    )  # stamped when the "your runs are done" check has covered it
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]  # typing ClassVar
        indexes = [models.Index(fields=["status", "created_at"])]

    def __str__(self) -> str:
        return f"GenerationRun {self.pk} ({self.status})"

    # Ownership and posting are derived through the application — single source of truth.
    @property
    def user(self):
        return self.job_application.user

    @property
    def posting(self) -> JobPosting:
        return self.job_application.posting


class DailyGenerationCount(models.Model):
    """How many runs a user started on one UTC day: what the daily cap reads. A table of its own,
    because run rows leave with their application, so counting them made create + delete in a loop
    free. Only ever incremented (`jac.queues.count_generations`); housekeeping drops past days."""

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="daily_generation_counts"
    )
    day = models.DateField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "day"], name="unique_daily_generation_count"
            )
        ]

    def __str__(self) -> str:
        return f"{self.user_id} on {self.day}: {self.count}"


def _attachment_path(instance, filename):
    """Private, per owner, unguessable. The original filename is dropped on purpose — it put
    `Zeugnis_Lukas.pdf` into a guessable URL; `label` carries the human name."""
    return f"cv_attachments/{instance.user_id}/{uuid4().hex}.pdf"


class CvAttachment(models.Model):
    """A user-owned PDF kept in the career DB and reused across applications (diploma,
    transcript, Arbeitszeugnis / reference letter, certificate, portfolio).

    Optionally linked to exactly one career entry (job / education / certification) so it
    travels with that entry's story — standalone when no link is set. Applications reference
    the attachments they want by id in `JobApplication.attachments` (ordered); the export
    merges them client-side (pdf-lib). `SET_NULL` on the links keeps a file alive as a
    standalone attachment when its entry is deleted."""

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="cv_attachments"
    )
    file = models.FileField(upload_to=_attachment_path, storage=PrivateStorage())
    label = models.CharField(max_length=120, blank=True)
    job = models.ForeignKey(
        Job,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="attachments",
    )
    education = models.ForeignKey(
        Education,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="attachments",
    )
    certification = models.ForeignKey(
        Certification,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="attachments",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]

    def __str__(self) -> str:
        return self.label or f"attachment {self.pk}"


class AccessToken(models.Model):
    """A personal token for the jac connector: it reads the career DB and the portfolio, writes
    applications and edits career entries over `/api/jac/mcp/`, and nothing else (`jac.tokens`'
    classes sit on that view only, never in DRF's defaults). It changes the public portfolio only
    when the user switched that on for it. It deletes nothing but a skill its own batch
    created, on undo. Only the SHA-256
    of the key is stored; the key itself is shown once. Revoking is deleting the row."""

    MAX_PER_USER = 10

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="access_tokens"
    )
    name = models.CharField(max_length=60, blank=True)
    # The key's first characters, so a list of tokens can tell them apart.
    prefix = models.CharField(max_length=12)
    key_hash = models.CharField(max_length=64, unique=True)
    # The user's "I agree" (Art. 49(1)(a) DSGVO), as for an API key: a token hands the career to
    # Claude, and so to Anthropic, also outside the EU. Revoking the token withdraws it. No token
    # exists without one: the serializer refuses, and the migration revoked the older tokens.
    transfer_consent_at = models.DateTimeField()
    # Whether Claude may change the public portfolio with this token: blocks, links and the
    # standard page. Off until the user switches it on, per token: a portfolio write is the
    # first thing a leaked token could change that every visitor sees.
    may_edit_portfolio = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.name or 'token'} ({self.prefix}…)"


def default_coach_scopes() -> list[str]:
    return ["sent", "career"]


class CoachLink(models.Model):
    """A read-only link for a career coach (the Arbeitsagentur's caseworker, a mandated coach):
    `jac.<domain>/coach/#coach_…`. It shows only what its `scopes` name (`jac.coach`), and never as
    the user: the coach's endpoints carry `CoachKeyAuthentication` alone, which leaves the user
    anonymous. Only the SHA-256 of the key is stored; the key is shown once. Each opening is kept
    (`CoachVisit`) and mails the owner, at most once an hour per link. Revoking is deleting the
    row."""

    class Scope(models.TextChoices):
        # The order is the settings page's and the coach page's.
        sent = "sent", _("Sent applications")
        drafts = "drafts", _("Drafts")
        responses = "responses", _("Responses (counts only)")
        letters = "letters", _("Cover letters")
        salary = "salary", _("Salary notes")
        fit = "fit", _("Fit ratings")
        career = "career", _("CV entries")

    MAX_PER_USER = 5

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="coach_links"
    )
    name = models.CharField(max_length=60, blank=True)
    # The key's first characters, so a list of links can tell them apart.
    prefix = models.CharField(max_length=12)
    key_hash = models.CharField(max_length=64, unique=True)
    # What the link shows: values of `Scope`, at least one (the serializer checks).
    scopes = models.JSONField(default=default_coach_scopes)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    # When the owner was last mailed about an opening: one mail per visit, not one per click.
    last_notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.name or 'coach link'} ({self.prefix}…)"


class CoachVisit(models.Model):
    """One opening of a coach link: when, and whether the page or the Excel file. No IP, no
    browser: the owner wants to know that it was used, not by whom it was read."""

    KEEP = 50

    class Kind(models.TextChoices):
        view = "view", _("Looked at the page")
        export = "export", _("Downloaded the Excel file")

    link = models.ForeignKey(CoachLink, on_delete=models.CASCADE, related_name="visits")
    kind = models.CharField(max_length=8, choices=Kind)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-at", "-pk"]


class CareerChange(models.Model):
    """One batch of career edits Claude applied over the connector (`jac.career_changes`).
    `imported` marks the batches the SPA took from a file before file mode went (2026-11). Each
    change keeps the touched fields as they were before and after, so the batch can be undone;
    `stamps` holds every touched entry's `updated_at` after the batch, so an undo can tell when
    the user has edited one since. A batch the user keeps (the SPA's change log) is deleted: the
    edits stay, the undo goes, for Claude too."""

    KEEP = 50

    class Source(models.TextChoices):
        claude = "claude", _("Claude")
        imported = "import", _("Imported")

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="career_changes"
    )
    source = models.CharField(max_length=10, choices=Source, default=Source.claude)
    # [{id, label, why, before, after}]; before is None for an entry the batch created.
    changes = models.JSONField(default=list)
    stamps = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    undone_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"career change {self.pk} ({len(self.changes)})"
