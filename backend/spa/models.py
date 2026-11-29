"""spa.models — user profile and (future) portfolio link models.

UserProfile is a one-to-one extension of auth.User created automatically
via post_save signal.  It holds identity, contact info, UI preferences, and
notification settings that don't belong on the auth.User model itself.
"""

from pathlib import Path
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from lukehirsch.storage import PrivateStorage
from spa.blocks import clean_block_data, missing_fields
from spa.distill import StyleDistiller


def _avatar_path(instance, filename):
    """Store one avatar per user, named by pk so uploads auto-replace."""
    return f"avatars/{instance.user_id}{Path(filename).suffix.lower()}"


def _signature_path(instance, filename):
    """Private, per owner, unguessable: a public signature image is a forger's gift."""
    return f"signatures/{instance.user_id}/{uuid4().hex}{Path(filename).suffix.lower()}"


def _block_image_path(instance, filename):
    """Namespace block images per owner; Django suffixes duplicates itself."""
    return f"portfolio/blocks/{instance.user_id}/{Path(filename).name}"


def _block_media_path(instance, filename):
    """Per owner, unguessable, and nothing of the upload's own name: a file called after its
    owner would say who's in it. The serializer has already swapped the extension for the one
    the bytes proved (spa.blocks.sniff_media)."""
    return f"portfolio/media/{instance.user_id}/{uuid4().hex}{Path(filename).suffix.lower()}"


class UserProfile(models.Model):
    """One-to-one extension of auth.User.

    Created automatically when a new User is saved.  Covers identity,
    professional contact links, locale, UI theme/accessibility preferences,
    and notification opt-ins.
    """

    class Theme(models.TextChoices):
        system = "system", _("Follow system")
        light = "light", _("Light")
        dark = "dark", _("Dark")

    class Contrast(models.TextChoices):
        normal = "normal", _("Normal")
        high = "high", _("High contrast")

    user = models.OneToOneField(
        "auth.User",
        on_delete=models.CASCADE,
        related_name="profile",
    )

    # Identity
    display_name = models.CharField(max_length=100, blank=True)
    avatar = models.ImageField(upload_to=_avatar_path, blank=True)
    bio = models.TextField(max_length=500, blank=True)
    signature = models.ImageField(
        upload_to=_signature_path, storage=PrivateStorage(), blank=True
    )
    handle = models.SlugField(max_length=40, unique=True, blank=True)
    # Whether portfolio.<BASE_DOMAIN>/<handle>/ shows the whole portfolio. Off until the owner says
    # so: a handle is minted at signup, and trying jac must not publish anyone's career DB. A link
    # the owner shares works either way (spa.portfolio.is_published).
    portfolio_public = models.BooleanField(default=False)
    # Whether an application's exports carry its portfolio link + QR unless the application says
    # otherwise (JobApplication.include_portfolio_link). Off until the owner says so: jac is
    # public, and someone trying it doesn't want their CV pointing at this site.
    portfolio_link_by_default = models.BooleanField(default=False)

    # Professional contact — also used to pre-fill job applications in JAC
    phone = models.CharField(max_length=30, blank=True)
    website = models.URLField(blank=True)
    linkedin_url = models.URLField(blank=True)
    github_url = models.URLField(blank=True)

    show_socials = models.BooleanField(default=False)

    # Postal address — the sender block on JAC cover letters.
    street = models.CharField(max_length=200, blank=True)
    address_line2 = models.CharField(max_length=200, blank=True)
    zip = models.CharField(max_length=20, blank=True)
    city = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, blank=True)

    # Locale — timezone key drives Celery reminder scheduling (Phase 5)
    timezone = models.CharField(max_length=64, default="CET")

    # UI preferences
    theme = models.CharField(max_length=6, choices=Theme, default=Theme.system)
    contrast = models.CharField(max_length=6, choices=Contrast, default=Contrast.normal)
    # The CV/letter accent (LayoutSpec.colors.accent). Blank = keep whatever the layout
    # template ships — a user picks a colour, they don't lose one. The SPA clamps it to a
    # readable contrast before rendering (lib/render/accent.ts).
    accent_color = models.CharField(
        max_length=7,
        blank=True,
        validators=[
            RegexValidator(
                r"^#[0-9a-fA-F]{6}$", "Use a 6-digit hex colour, e.g. #1a5fb4."
            )
        ],
    )

    # Notifications
    email_reminders = models.BooleanField(default=True)

    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Profile({self.user})"


# The writing rules every account starts with; the migrations that added them gave existing
# accounts the same ones (spa.0002 the first two, spa.0006 the opening and the fit claims).
OPENING_RULE = (
    "Open with the candidate's own story: a concrete experience, moment or genuine motivation, "
    "told plainly, and only then the link to the organisation. Never a thesis that restates "
    "the posting's requirements, and never a paraphrase of the posting or the company "
    "(DE: 'Sie suchen …', 'Ihr Unternehmen …', 'Mit großem Interesse …'; "
    "EN: 'You are looking for …')."
)
FIT_RULE = (
    "Let the evidence speak: no sentence that tells the reader the candidate matches the role "
    "(DE: 'Genau diese Mischung beschreibt eure Stelle', 'Das ist genau das, was ihr sucht'; "
    "EN: 'That's exactly what you're looking for')."
)
DEFAULT_STYLE_RULES = (
    "No em or en dashes as punctuation. Use commas, colons, full stops or parentheses.\n"
    "No 'not X but Y' antithesis constructions (DE: 'nicht nur … sondern', "
    "'kein … sondern'), and no other recognisable AI writing tics.\n"
    f"{OPENING_RULE}\n{FIT_RULE}"
)
MAX_STYLE_RULES_LEN = 2000  # they land in every letter prompt
MAX_DOSSIER_LEN = 2000  # so does the dossier

# An anecdote's fields. The story can run long: it's the user's own telling, read by Claude when
# a posting matches. What it shows is a line or two.
MAX_ANECDOTES = 50
MAX_ANECDOTE_TITLE_LEN = 120
MAX_STORY_LEN = 3000
MAX_SHOWS_LEN = 500
MAX_FITS_WHEN_LEN = 500


class Anecdote(models.Model):
    """A story from the user's life, in their words: an anchor for a personal touch.

    The facts live in `story` and nowhere else. `shows` is what the story says about the user
    without any of its facts (values, how they work, what drives them); the personality dossier is
    written from those lines alone. `use` says whether the story itself may ever reach a letter:
    `vibe` (the default) never does, only what it shows; `story` may open a letter for a posting
    that matches `fits_when`. Claude proposes the split when it saves one, the user confirms it
    (`rules/personality.md`)."""

    class Use(models.TextChoices):
        vibe = "vibe", _("Vibe only")
        story = "story", _("Story")

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="anecdotes"
    )
    title = models.CharField(max_length=MAX_ANECDOTE_TITLE_LEN)
    story = models.TextField(max_length=MAX_STORY_LEN)
    shows = models.TextField(blank=True, max_length=MAX_SHOWS_LEN)
    use = models.CharField(
        max_length=8, choices=Use.choices, default=Use.vibe, db_default=Use.vibe
    )
    fits_when = models.TextField(blank=True, max_length=MAX_FITS_WHEN_LEN)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return self.title


def anecdote_shows(user) -> list[str]:
    """What the user's anecdotes show: the only thing the dossier is written from."""
    return list(
        Anecdote.objects.filter(user=user)
        .exclude(shows="")
        .values_list("shows", flat=True)
    )


class PersonalityProfile(models.Model):
    """Per-user personality: the dossier (who the user is, without facts), the letter tone×focus
    default, the user's writing rules, and a cached writing-style dossier distilled from a pasted
    sample. All of it feeds the letter writers, jac's own and Claude's. The stories behind the
    dossier are the user's `anecdotes`."""

    class Tone(models.TextChoices):
        personal = "personal", _("Personal")
        neutral = "neutral", _("Neutral")
        formal = "formal", _("Formal")

    class Focus(models.TextChoices):
        soft_skill = "soft_skill", _("Soft-skill focus")
        balanced = "balanced", _("Balanced")
        technical = "technical", _("Technical focus")

    user = models.OneToOneField(
        "auth.User", on_delete=models.CASCADE, related_name="personality"
    )
    # Who the user is, without a single fact: written by Claude through the connector, by the
    # user, or by jac from what the anecdotes show. Never a source of facts for a letter.
    dossier = models.TextField(blank=True, max_length=MAX_DOSSIER_LEN)
    dossier_updated_at = models.DateTimeField(null=True, blank=True)

    # letter paramters
    letter_tone = models.CharField(
        max_length=16, choices=Tone.choices, default=Tone.neutral
    )
    letter_focus = models.CharField(
        max_length=16, choices=Focus.choices, default=Focus.balanced
    )
    # Writing rules, one per line: every letter writer follows them (jac's own and Claude's).
    # The four toggles turn jac's own checks on (jac/style.py), which flag a slip as a warning.
    # db_default as well: the columns keep their defaults in the database, so code that doesn't
    # know them (the previous image after a rollback, another branch on a laptop) can still
    # create a profile, and with it an account.
    style_rules = models.TextField(
        blank=True,
        default=DEFAULT_STYLE_RULES,
        db_default=DEFAULT_STYLE_RULES,
        max_length=MAX_STYLE_RULES_LEN,
    )
    style_no_dashes = models.BooleanField(default=True, db_default=True)
    style_no_antithesis = models.BooleanField(default=True, db_default=True)
    style_candidate_first = models.BooleanField(default=True, db_default=True)
    style_no_fit_claims = models.BooleanField(default=True, db_default=True)
    # writing style probe
    writing_sample = models.TextField(blank=True)
    style_dossier = models.TextField(blank=True)  # ai destill
    sample_updated_at = models.DateTimeField(null=True, blank=True)
    style_built_at = models.DateTimeField(null=True, blank=True)

    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Personality({self.user})"

    def dossier_stale(self) -> bool:
        """Whether an anecdote says more than the dossier: one that shows something while there
        is none, or one changed after it was written."""
        anecdotes = Anecdote.objects.filter(user_id=self.user_id)
        if self.dossier_updated_at is None:
            return anecdotes.exclude(shows="").exists()
        return anecdotes.filter(updated_at__gt=self.dossier_updated_at).exists()

    def write_dossier(self, text: str) -> None:
        self.dossier = text
        self.dossier_updated_at = timezone.now()
        self.save(update_fields=["dossier", "dossier_updated_at", "updated_at"])

    # --- writing-style cache (mirror of the dossier cache above) --------------------------

    def has_sample(self) -> bool:
        return bool((self.writing_sample or "").strip())

    def style_stale(self) -> bool:
        if self.style_built_at is None:
            return True
        return bool(
            self.sample_updated_at and self.sample_updated_at > self.style_built_at
        )

    def ensure_style_dossier(self, executor) -> str:
        """Return the style dossier, distilling (1 LLM call) if missing or stale. '' if no sample."""
        if not self.has_sample():
            return ""
        if self.style_dossier and not self.style_stale():
            return self.style_dossier

        text = StyleDistiller(self.writing_sample, executor=executor).distill()
        if text:
            self.style_dossier = text
            self.style_built_at = timezone.now()
            self.save(update_fields=["style_dossier", "style_built_at", "updated_at"])
        return self.style_dossier or ""


class PortfolioBlock(models.Model):
    """Owner-authored portfolio content the career DB can't hold: markdown text, a captioned
    image, a quote, key figures, a call to action, a link list, or an audio or video file.
    What each kind needs is in spa/blocks.py; the kind's own fields live in `data`.
    Domain-taggable so every filtering axis that applies to career entries applies to blocks
    too; `favourite` = featured-by-default (same axis as `CvEntry.favourite`, no cap — blocks
    are already hand-curated). Public id grammar: `block:<pk>` beside the career ids (`job:12`).
    """

    class Kind(models.TextChoices):
        text = "text", _("Text")
        image = "image", _("Image")
        quote = "quote", _("Quote")
        figures = "figures", _("Key figures")
        cta = "cta", _("Call to action")
        linklist = "linklist", _("Link list")
        media = "media", _("Audio or video")

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="portfolio_blocks"
    )
    kind = models.CharField(max_length=8, choices=Kind, default=Kind.text)
    title = models.CharField(max_length=200, blank=True)
    # Markdown for text blocks; the quote; a caption (image, media); a pitch (cta); a lead line.
    body = models.TextField(blank=True)
    # The image of an image block; a media block's poster.
    image = models.ImageField(upload_to=_block_image_path, blank=True)
    media = models.FileField(upload_to=_block_media_path, blank=True)
    data = models.JSONField(default=dict, blank=True)
    alt_text = models.CharField(max_length=200, blank=True)
    domains = models.ManyToManyField(
        "jac.Domain", blank=True, related_name="portfolio_blocks"
    )
    links = models.JSONField(default=list, blank=True)
    favourite = models.BooleanField(default=False)
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.title or f"{self.kind} block {self.pk}"

    def clean(self):
        """A block must carry its kind's payload. DRF doesn't call full_clean — the
        serializer runs the same spa.blocks rules; this keeps admin/forms honest (the CvEntry
        pattern, jac/models.py:200)."""
        super().clean()
        missing = missing_fields(
            self.kind, body=self.body, image=self.image, media=self.media
        )
        if missing:
            raise ValidationError(missing)
        try:
            self.data = clean_block_data(self.kind, self.data)
        except serializers.ValidationError as exc:
            raise ValidationError(
                {"data": [str(m) for m in exc.detail["data"]]}
            ) from exc


class PortfolioLink(models.Model):
    """A personalised public portfolio URL (`portfolio.<domain>/<handle>/<slug>/`).

    `manual` links are owner-named and hand-curated; `application` links are minted by
    jac via `spa.portfolio.link_for_application` (readable-plus-entropy slug) and render
    the application's tailored selection — live while draft, frozen at the `sent`
    transition (`spa.portfolio.freeze_link`). Revocation is a timestamp, not a delete:
    the public queryset filters `revoked_at__isnull=True` (revoked ≡ never-existed →
    identical 404s) and the partial unique constraint below allows one *active* link per
    application while keeping revoked history for regenerate.

    The `standard` row is no link: it's the owner's standard page, what their home shows a
    visitor who skips the questions (`spa.portfolio.standard_page`). One per owner, made on
    its first save. Its slug is "", which no path can name, and the link endpoints never
    list it.
    """

    class Kind(models.TextChoices):
        manual = "manual", _("Manual")
        application = "application", _("Application")
        standard = "standard", _("Standard page")

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="portfolio_links"
    )
    slug = models.SlugField(max_length=80)
    kind = models.CharField(max_length=12, choices=Kind, default=Kind.manual)
    title = models.CharField(max_length=200, blank=True)
    intro = models.TextField(blank=True)
    is_default = models.BooleanField(default=False)
    application = models.ForeignKey(
        "jac.JobApplication",
        on_delete=models.SET_NULL,  # a frozen page survives application deletion
        null=True,
        blank=True,
        related_name="portfolio_links",
    )

    content = models.JSONField(default=dict, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["application"],
                condition=Q(revoked_at__isnull=True, application__isnull=False),
                name="one_active_link_per_application",
            ),
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(is_default=True, revoked_at__isnull=True),
                name="one_default_link_per_user",
            ),
            models.UniqueConstraint(
                fields=["user", "slug"],
                condition=Q(revoked_at__isnull=True),
                name="unique_active_slug_per_user",
            ),
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(kind="standard", revoked_at__isnull=True),
                name="one_standard_page_per_user",
            ),
        ]

    def __str__(self):
        state = ", revoked" if self.revoked_at else ""
        return f"/{self.slug} ({self.kind}{state})"

    @property
    def active(self) -> bool:
        return self.revoked_at is None

    def save(self, *args, **kwargs):
        """Enforce one active default link per user: promoting this row demotes the
        others FIRST (before super().save()), so the partial-unique constraint never
        trips mid-flight. A revoked link never holds defaulthood."""
        if self.is_default and self.revoked_at is None:
            others = PortfolioLink.objects.filter(
                user=self.user, is_default=True, revoked_at__isnull=True
            )
            if self.pk:
                others = others.exclude(pk=self.pk)
            others.update(is_default=False)
        super().save(*args, **kwargs)

    def revoke(self) -> None:
        """Idempotent soft-kill: the public path 404s from the next request on."""
        if self.revoked_at is None:
            self.revoked_at = timezone.now()
            self.save(update_fields=["revoked_at", "updated_at"])


class PortfolioVisit(models.Model):
    """Daily visit bucket per link — deliberately GDPR-light (no IP/UA/timestamps) and
    bounded at links × days. Bumped by the public resolve view (guide 2), which skips
    the owner's own previews. Native-flow traffic is deliberately untracked (bots)."""

    link = models.ForeignKey(
        PortfolioLink, on_delete=models.CASCADE, related_name="visits"
    )
    day = models.DateField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["link", "day"], name="one_visit_row_per_link_day"
            )
        ]

    def __str__(self):
        return f"{self.link.slug} {self.day}: {self.count}"
