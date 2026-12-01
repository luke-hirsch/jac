"""The coach link (Account → Career coach): a read-only view of what the user picks, for a career
coach such as the Arbeitsagentur's caseworker, by a key in the link's fragment
(`jac.<domain>/coach/#coach_…`).

The key opens two endpoints (`CoachView`, `CoachExportView`) and nothing else:
`CoachKeyAuthentication` sits on those alone and leaves the request's user anonymous, so no code
path there can act as the owner. What a link shows is `coach_payload`, built field by field: a
field the models gain later stays off every link until someone adds it here.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.mail import send_mail
from django.db.models import F, Q
from django.utils import timezone
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission
from rest_framework.settings import api_settings
from rest_framework.throttling import SimpleRateThrottle

from jac.cover_letter import candidate_name
from jac.models import (
    Certification,
    CoachLink,
    CoachVisit,
    Education,
    Job,
    JobApplication,
    Language,
    Project,
    Skill,
)

logger = logging.getLogger(__name__)

KEY_PREFIX = "coach_"
# One mail per visit, not one per click: a coach who looks, then downloads, is one visit.
NOTIFY_EVERY = timedelta(hours=1)
# The owner's day, when the profile's zone is unknown: the Agentur reads German dates.
FALLBACK_TZ = "Europe/Berlin"


def hash_key(key: str) -> str:
    # 32 random bytes: nothing to brute-force, so a plain digest is enough (as for jac.tokens).
    return hashlib.sha256(key.encode()).hexdigest()


def ordered_scopes(scopes) -> list[str]:
    """The known picks among `scopes`, once each, in `CoachLink.Scope`'s order."""
    wanted = set(scopes)
    return [s for s in CoachLink.Scope.values if s in wanted]


def mint_coach_link(
    user, name: str = "", *, scopes: list[str] | None = None
) -> tuple[CoachLink, str]:
    """A new link and its key. The key exists only in this return value."""
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    link = CoachLink.objects.create(
        user=user,
        name=name,
        prefix=key[:12],
        key_hash=hash_key(key),
        scopes=ordered_scopes(scopes) if scopes is not None else ["sent", "career"],
    )
    return link, key


# ── The coach's request ─────────────────────────────────────────────────────────────────────────


class CoachKeyAuthentication(BaseAuthentication):
    """`Authorization: Bearer coach_…`. The request stays anonymous: `request.auth` is the link,
    `request.user` is nobody. No header: None, and `HasCoachLink` answers 401."""

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if not parts or parts[0].lower() != b"bearer":
            return None
        if len(parts) != 2:
            raise AuthenticationFailed("This link is incomplete.")
        key = parts[1].decode(errors="replace")
        link = (
            CoachLink.objects.select_related("user", "user__profile")
            .filter(key_hash=hash_key(key))
            .first()
            if key.startswith(KEY_PREFIX)
            else None
        )
        if link is None or not link.user.is_active:
            raise AuthenticationFailed("This link no longer works.")
        return AnonymousUser(), link

    def authenticate_header(self, request):
        return 'Bearer realm="jac-coach"'


class HasCoachLink(BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.auth, CoachLink)


class CoachThrottle(SimpleRateThrottle):
    """Per link, not per address: behind the lab's proxies every visitor has the same one."""

    scope = "coach"

    def get_rate(self):
        # Read live, like lukehirsch.throttling: `override_settings` can't reach the class attribute.
        return api_settings.DEFAULT_THROTTLE_RATES.get(self.scope)

    def get_cache_key(self, request, view):
        if not isinstance(request.auth, CoachLink):
            return None
        return self.cache_format % {"scope": self.scope, "ident": request.auth.pk}


# ── What a link shows ───────────────────────────────────────────────────────────────────────────


def owner_tz(user) -> ZoneInfo:
    profile = getattr(user, "profile", None)
    try:
        return ZoneInfo(getattr(profile, "timezone", "") or FALLBACK_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(FALLBACK_TZ)


def _day(moment: datetime | None, tz: ZoneInfo) -> str | None:
    return moment.astimezone(tz).date().isoformat() if moment else None


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _address(address) -> str:
    if address is None:
        return ""
    town = " ".join(p for p in (address.zip, address.city) if p)
    return ", ".join(p for p in (address.street, town) if p)


def _state(app: JobApplication) -> str:
    """What a row says about where the application is. A sent one is "sent" or "follow_up",
    never its response: responses are counts only."""
    if app.sent_at is not None:
        return "follow_up" if app.status == app.StatusChoices.follow_up_sent else "sent"
    if app.status in (app.StatusChoices.draft, app.StatusChoices.approved):
        return app.status
    return "inactive"


def _row(app: JobApplication, scopes: list[str], tz: ZoneInfo) -> dict:
    posting = app.posting
    address = getattr(posting, "address", None)
    row = {
        "title": posting.title,
        "company": address.company if address else "",
        "address": _address(address),
        "posting_url": posting.source_url,
        "created_on": _day(app.created_at, tz),
        "sent_on": _day(app.sent_at, tz),
        "delivery": app.delivery_method,
        "state": _state(app),
    }
    if "letters" in scopes:
        row["letter"] = app.cover_letter
    if "salary" in scopes:
        row["salary_note"] = app.salary_note
    if "fit" in scopes:
        row["fit"] = app.fit
    return row


def _responses(sent) -> dict:
    outcomes = JobApplication.ResponseOutcome
    answered = [
        a.response_outcome or outcomes.other
        for a in sent
        if a.status == JobApplication.StatusChoices.response
    ]
    counts = {o: answered.count(o) for o in outcomes.values}
    return {
        "total": len(answered),
        **counts,
        "waiting": len(sent) - len(answered),
    }


def _career(user) -> dict:
    newest = F("started").desc(nulls_last=True)
    return {
        "jobs": [
            {
                "title": j.title,
                "company": j.company,
                "city": j.location.city if j.location else "",
                "job_type": j.job_type,
                "started": _iso(j.started),
                "ended": _iso(j.ended),
                "description": j.description,
            }
            for j in Job.objects.filter(user=user)
            .select_related("location")
            .order_by(newest)
        ],
        "education": [
            {
                "institution": e.institution,
                "degree": e.degree or "",
                "field_of_study": e.field_of_study,
                "city": e.location.city if e.location else "",
                "started": _iso(e.started),
                "ended": _iso(e.ended),
                "grade": e.grade or "",
                "description": e.description,
            }
            for e in Education.objects.filter(user=user)
            .select_related("location")
            .order_by(newest)
        ],
        "projects": [
            {
                "name": p.name,
                "started": _iso(p.started),
                "ended": _iso(p.ended),
                "url": p.url,
                "description": p.description,
            }
            for p in Project.objects.filter(user=user).order_by(newest)
        ],
        "certifications": [
            {
                "name": c.name,
                "issuer": c.issuer,
                "issued_on": _iso(c.issued_on),
                "expires_on": _iso(c.expires_on),
            }
            for c in Certification.objects.filter(user=user).order_by(
                F("issued_on").desc(nulls_last=True)
            )
        ],
        "skills": [
            {"name": s.name, "category": s.category, "proficiency": s.proficiency}
            for s in Skill.objects.filter(user=user).order_by("category", "name")
        ],
        "languages": [
            {"name": lang.name, "fluency": lang.fluency}
            for lang in Language.objects.filter(user=user).order_by("name")
        ],
    }


def coach_payload(user, scopes) -> dict:
    """Everything a link with these picks shows: the page renders it, the Excel file is built
    from it. Sent = it has a `sent_at`, whatever happened since; a draft never left."""
    scopes = ordered_scopes(scopes)
    tz = owner_tz(user)
    data: dict = {"owner": {"name": candidate_name(user)}, "scopes": scopes}
    apps = JobApplication.objects.filter(user=user).select_related("posting__address")
    sent = list(apps.filter(sent_at__isnull=False).order_by("-sent_at", "-pk"))
    if "sent" in scopes:
        data["sent"] = [_row(a, scopes, tz) for a in sent]
    if "drafts" in scopes:
        drafts = apps.filter(sent_at__isnull=True).order_by("-created_at", "-pk")
        data["drafts"] = [_row(a, scopes, tz) for a in drafts]
    if "responses" in scopes:
        data["responses"] = _responses(sent)
    if "career" in scopes:
        data["career"] = _career(user)
    return data


# ── Openings ────────────────────────────────────────────────────────────────────────────────────


def record_visit(link: CoachLink, kind: str) -> None:
    """Keep the opening (the last `CoachVisit.KEEP`), and mail the owner unless this visit
    already did. The conditional stamp stops two parallel requests from mailing twice."""
    now = timezone.now()
    CoachVisit.objects.create(link=link, kind=kind)
    kept = list(link.visits.values_list("pk", flat=True)[: CoachVisit.KEEP])
    link.visits.exclude(pk__in=kept).delete()
    CoachLink.objects.filter(pk=link.pk).update(last_used_at=now)
    due = (
        CoachLink.objects.filter(pk=link.pk)
        .filter(
            Q(last_notified_at__isnull=True)
            | Q(last_notified_at__lte=now - NOTIFY_EVERY)
        )
        .update(last_notified_at=now)
    )
    if due and link.user.email:
        _notify(link, kind, now)


def _phrase(label) -> str:
    """A pick's label inside a sentence: "Sent applications" → "sent applications", "CV entries"
    stays."""
    label = str(label)
    return label if label[:2].isupper() else label[:1].lower() + label[1:]


def _notify(link: CoachLink, kind: str, at: datetime) -> None:
    tz = owner_tz(link.user)
    when = at.astimezone(tz).strftime("%-d %b %Y at %H:%M")
    what = (
        "downloaded the Excel file"
        if kind == CoachVisit.Kind.export
        else "looked at the page"
    )
    named = f' "{link.name}"' if link.name else ""
    shows = ", ".join(
        _phrase(CoachLink.Scope(s).label) for s in ordered_scopes(link.scopes)
    )
    revoke = f"{settings.FRONTEND_URL}/account/coach"
    subject = f"Your coach link{named} was opened"
    body = "\n\n".join(
        [
            f"Your coach link{named} was opened on {when} ({tz.key}): someone {what}.",
            f"It shows: {shows}.",
            f"If you don't know who that was, revoke the link in jac: {revoke}",
            "You get this mail at most once an hour per link while it's in use.",
        ]
    )
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [link.user.email])
    except Exception:  # the opening is kept either way, and the owner sees it in jac
        logger.exception("coach link %s: the mail didn't go", link.pk)
