"""What the legal pages promise, and the parts of it code can prove (guide 07).

- /legal/<page>/ renders for anyone, on every host. The operator — not a portfolio's owner —
  answers for every portfolio, so the imprint reads the operator's identity from their
  profile (PORTFOLIO_OWNER_USERNAME). Nothing personal is hardcoded in the public repo.
- The Django-rendered pages link each other and are linked from the landing. The SPA footer is a
  component (no jsdom here), so it's checked in the guide's Verification.
- They wear the SPA's look (guide 31): the stylesheet the build's manifest names, the site
  owner's colour as `--brand`, and no colour of their own.
- Art. 17: deleting an account removes the user's files (public + private, orphans included)
  and their LLM request logs, not only the rows that cascade from auth.User.

The deletion class carries the `files` skip group: real files under throwaway roots.
"""

import base64
import json
import re
import shutil
import tempfile
from pathlib import Path
from smtplib import SMTPException
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings, tag
from rest_framework.test import APITestCase

from jac.models import CvAttachment
from llm_connector.models import LLMRequestLog
from lukehirsch.test_media import own_media_roots
from spa.models import PersonalityProfile, PortfolioBlock, UserProfile

PDF = b"%PDF-1.5\nzeugnis"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
PAGES = ("imprint", "privacy", "terms")


@override_settings(
    PORTFOLIO_OWNER_USERNAME="lukas",
    BASE_DOMAIN="testserver",
    LEGAL_CONTACT_EMAIL="",
)
class LegalPagesTests(TestCase):
    def setUp(self):
        self.lukas = User.objects.create_user(
            username="lukas",
            password="pw",
            email="lukas@example.com",
            first_name="Lukas",
            last_name="Hirsch",
        )
        UserProfile.objects.filter(user=self.lukas).update(
            street="Musterstraße 1", zip="10115", city="Berlin", country="Deutschland"
        )

    def test_every_legal_page_renders_anonymously(self):
        for page in PAGES:
            r = self.client.get(f"/legal/{page}/")
            self.assertEqual(r.status_code, 200, page)
            self.assertIn("text/html", r["Content-Type"])

    def test_an_unknown_page_is_404(self):
        self.assertEqual(self.client.get("/legal/cookies/").status_code, 404)

    def test_the_imprint_names_the_operator_from_their_profile(self):
        r = self.client.get("/legal/imprint/")
        for fact in (
            "Lukas Hirsch",
            "Musterstraße 1",
            "10115",
            "Berlin",
            "lukas@example.com",
        ):
            self.assertContains(r, fact)

    def test_the_imprint_prints_the_real_name_over_the_display_name(self):
        """§ 5 DDG wants the operator's name; a display name can be anything."""
        UserProfile.objects.filter(user=self.lukas).update(display_name="lukehirsch")
        r = self.client.get("/legal/imprint/")
        self.assertContains(r, "Lukas Hirsch")
        self.assertNotContains(r, "lukehirsch")

    @override_settings(LEGAL_CONTACT_EMAIL="impressum@example.com")
    def test_a_dedicated_contact_address_wins_over_the_login_email(self):
        r = self.client.get("/legal/imprint/")
        self.assertContains(r, "impressum@example.com")
        self.assertNotContains(r, "lukas@example.com")

    @override_settings(LLM_LOG_RETENTION_DAYS=30)
    def test_the_privacy_page_states_the_configured_log_retention(self):
        """The housekeeping job and the promise read one setting, so they can't drift apart."""
        self.assertContains(self.client.get("/legal/privacy/"), "nach 30 Tagen")

    def test_a_portfolio_owner_is_not_the_operator(self):
        """portfolio.<base>/jane/ is Jane's portfolio, but Lukas runs the service: the imprint it
        links names him, not her."""
        jane = User.objects.create_user(
            username="jane", password="pw", first_name="Janet"
        )
        UserProfile.objects.filter(user=jane).update(
            handle="jane", portfolio_public=True
        )
        r = self.client.get("/legal/imprint/")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Lukas Hirsch")
        self.assertNotContains(r, "Janet")

    def test_the_pages_name_the_addresses_jac_serves(self):
        """The app on jac.<base>, every portfolio under one path on portfolio.<base>."""
        self.assertContains(self.client.get("/legal/privacy/"), "jac.testserver")
        for page in PAGES:
            r = self.client.get(f"/legal/{page}/")
            self.assertContains(r, "portfolio.testserver/&lt;name&gt;", msg_prefix=page)

    def test_every_legal_page_links_all_three(self):
        for page in PAGES:
            r = self.client.get(f"/legal/{page}/")
            for target in PAGES:
                self.assertContains(r, f'href="/legal/{target}/"', msg_prefix=page)

    def test_the_privacy_page_covers_claude_like_an_api_key(self):
        """A token sends the career to Anthropic through the user's Claude account: what goes,
        on which consent, and how to withdraw it, as for an API key (section 8), and Anthropic
        as a recipient (section 11)."""
        r = self.client.get("/legal/privacy/")
        for phrase in (
            "Verbindest du Claude über den Connector",
            "bevor du den ersten Token anlegst",
            "dabei löschen wir deine Tokens",
            "dabei löschen wir deine Schlüssel",
            "https://www.anthropic.com/legal/consumer-terms",
            "auch über dein Claude-Konto",
        ):
            with self.subTest(phrase=phrase):
                self.assertContains(r, phrase)

    def test_the_privacy_page_covers_the_coach_link(self):
        """A coach link hands what the user ticked to whoever holds it: what can go, what never
        goes, the mail on each opening, how it ends, and the link among the login data."""
        r = self.client.get("/legal/privacy/")
        for phrase in (
            "Legst du einen Lesezugang",
            "Notizen, Anekdoten und deine Schlüssel sieht sie nie",
            "schreiben dir eine E-Mail, wenn er geöffnet wird",
            "Löschst du den Link, funktioniert er ab dann nicht mehr",
            "Lesezugänge für Beraterinnen und Berater (nur als Prüfsumme",
        ):
            with self.subTest(phrase=phrase):
                self.assertContains(r, phrase)

    def test_the_privacy_page_says_block_audio_and_video_are_public_files(self):
        """Blocks can carry audio and video now (guide 26): public at their address like the
        images (section 7), and gone with the account (section 12)."""
        r = self.client.get("/legal/privacy/")
        for phrase in (
            "Bilder, Audio- und Videodateien von Portfolio-Blöcken",
            "deine aktiven Portfolio-Blöcke mit Bildern, Audio und Video",
            "Bilder, Audio- und Videodateien deiner Portfolio-Blöcke",
        ):
            with self.subTest(phrase=phrase):
                self.assertContains(r, phrase)

    def test_the_privacy_page_says_what_happens_not_where_to_click(self):
        """It says what happens to the data. Where a setting lives is the app's business, and it
        moves (Account → LLM → Claude became a section of Account → LLM)."""
        self.assertNotContains(self.client.get("/legal/privacy/"), "Account →")

    def test_the_legal_pages_name_no_infrastructure(self):
        """They say what data goes where and why. What it runs on is nobody's business."""
        for page in PAGES:
            r = self.client.get(f"/legal/{page}/")
            for word in (
                "Mac mini",
                "Grafikkarte",
                "zu Hause",
                "Hardware",
                "Docker",
                "nginx",
                "Reverse Proxy",
                "IONOS",
                "Strato",
            ):
                self.assertNotContains(r, word, msg_prefix=page)

    def test_the_landing_links_the_legal_pages(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        for target in PAGES:
            self.assertContains(r, f'href="/legal/{target}/"')

    def test_the_privacy_page_names_the_remembered_colour(self):
        """The SPA remembers the last page's colour in localStorage under `brand`, so the next
        load paints in it at once (guide 31). Section 4 lists every key the browser keeps."""
        r = self.client.get("/legal/privacy/")
        for key in ("<code>appearance</code>", "<code>brand</code>"):
            with self.subTest(key=key):
                self.assertContains(r, key)


# A colour in a page's own markup: `#` and 3 to 8 hex digits, not an HTML entity (`&#8212;`).
HEX_COLOUR = re.compile(r"(?<![&\w])#[0-9a-fA-F]{3,8}\b")
DJANGO_PAGES = ("/", *(f"/legal/{page}/" for page in PAGES))


@override_settings(
    PORTFOLIO_OWNER_USERNAME="lukas",
    BASE_DOMAIN="testserver",
    LEGAL_CONTACT_EMAIL="",
)
class DjangoPagesWearTheThemeTests(TestCase):
    """Guide 31: the apex landing and the legal pages render without the SPA, but they link the
    stylesheet it is built with, so frontend/src/theme.css dresses them too. In prod that's the
    hashed file the build's manifest names (settings.SPA_MANIFEST); without a build, Vite's
    dev path. The colour is the site owner's, inlined on <html> as `--brand`, as the SPA sets it.
    The pages keep their own layout but pick no colour: the indigo they hard-coded is gone."""

    def setUp(self):
        self.lukas = User.objects.create_user(username="lukas", password="pw")
        build = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, build)
        self.manifest = build / "manifest.json"
        self.manifest.write_text(
            json.dumps(
                {
                    "index.html": {
                        "file": "assets/index-abc123.js",
                        "isEntry": True,
                        "css": ["assets/index-def456.css"],
                    }
                }
            )
        )

    def _pick(self, colour):
        UserProfile.objects.filter(user=self.lukas).update(accent_color=colour)

    def test_every_page_links_the_built_stylesheet(self):
        with override_settings(SPA_MANIFEST=self.manifest):
            for url in DJANGO_PAGES:
                with self.subTest(url=url):
                    self.assertContains(
                        self.client.get(url),
                        '<link rel="stylesheet" href="/assets/index-def456.css" />',
                    )

    def test_without_a_build_every_page_links_vites_dev_stylesheet(self):
        """A checkout has no webroot: `./dev` serves the pages through Vite's proxy, and Vite
        answers a stylesheet link to the source with the compiled CSS."""
        with override_settings(SPA_MANIFEST=self.manifest.parent / "missing.json"):
            for url in DJANGO_PAGES:
                with self.subTest(url=url):
                    self.assertContains(
                        self.client.get(url),
                        '<link rel="stylesheet" href="/src/index.css" />',
                    )

    def test_every_page_wears_the_site_owners_colour(self):
        """On <html>, where the SPA sets it: theme.css declares its tokens on :root, so only there
        do they re-resolve with it. Lower case, as `brand_for` hands it out."""
        self._pick("#8F4700")
        for url in DJANGO_PAGES:
            with self.subTest(url=url):
                self.assertRegex(
                    self.client.get(url).content.decode(),
                    r'<html lang="\w+" style="--brand: #8f4700">',
                )

    def test_without_a_colour_the_theme_wears_its_fallback(self):
        """No `--brand` at all, so theme.css's own line applies. An empty one would count as set."""
        for url in DJANGO_PAGES:
            with self.subTest(url=url):
                self.assertNotContains(self.client.get(url), "--brand")

    def test_a_portfolio_owners_colour_is_not_the_sites(self):
        """jane's colour is her portfolio's; these pages are the operator's."""
        jane = User.objects.create_user(username="jane", password="pw")
        UserProfile.objects.filter(user=jane).update(
            handle="jane", portfolio_public=True, accent_color="#1a7f56"
        )
        for url in DJANGO_PAGES:
            with self.subTest(url=url):
                self.assertNotContains(self.client.get(url), "#1a7f56")

    def test_no_page_picks_a_colour_of_its_own(self):
        """The landing and the legal pages hard-coded indigo (#4f46e5, #818cf8 in dark) and a
        palette of greys. Their colours are the theme's tokens now; the only one in the markup
        is the site owner's."""
        self._pick("#8f4700")
        for url in DJANGO_PAGES:
            with self.subTest(url=url):
                html = self.client.get(url).content.decode()
                self.assertEqual(set(HEX_COLOUR.findall(html)), {"#8f4700"})


def _png(name="x.png"):
    return SimpleUploadedFile(name, PNG, content_type="image/png")


@tag("files")
@override_settings(**own_media_roots())
class AccountDeletionTests(APITestCase):
    """DELETE /api/spa/account/ keeps the privacy policy's Art. 17 promise."""

    URL = "/api/spa/account/"

    def setUp(self):
        self.alice = User.objects.create_user(username="alice", password="pw")
        self.bob = User.objects.create_user(username="bob", password="pw")

        self.attachment = CvAttachment.objects.create(
            user=self.alice, file=SimpleUploadedFile("zeugnis.pdf", PDF)
        )
        profile = UserProfile.objects.get(user=self.alice)
        profile.avatar = _png("me.png")
        profile.signature = _png("sig.png")
        profile.save()
        self.old_signature = profile.signature.path
        # Re-upload: the first signature file is now referenced by no row (an orphan).
        profile.signature = _png("sig.png")
        profile.save()
        self.profile = profile
        self.block = PortfolioBlock.objects.create(
            user=self.alice, kind="image", image=_png("block.png")
        )

        self.bobs_attachment = CvAttachment.objects.create(
            user=self.bob, file=SimpleUploadedFile("bob.pdf", PDF)
        )
        for user in (self.alice, self.bob):
            LLMRequestLog.objects.create(
                user=user, provider="fake", model="m", request_messages=[]
            )

        self.client.force_login(self.alice)

    def _delete_account(self):
        # The view demands a fresh re-auth (allauth); that flow has its own tests.
        with (
            patch("spa.views.did_recently_authenticate", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            r = self.client.delete(self.URL)
        self.assertEqual(r.status_code, 204, r.content)

    @override_settings(
        PORTFOLIO_OWNER_USERNAME="bob", LEGAL_CONTACT_EMAIL="ops@example.com"
    )
    def test_the_operator_learns_the_deleted_id_and_nothing_else(self):
        """Privacy section 10: a restore brings deleted accounts back, and they get deleted again.
        So the list has to live outside the backups, and it holds a number."""
        User.objects.filter(pk=self.alice.pk).update(email="alice@example.com")
        alice_id = self.alice.pk
        self._delete_account()
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["ops@example.com"])
        text = f"{message.subject} {message.body}"
        self.assertIn(str(alice_id), text)
        self.assertNotIn("alice", text)

    def test_no_operator_means_no_mail_and_the_deletion_still_works(self):
        self._delete_account()
        self.assertEqual(mail.outbox, [])
        self.assertFalse(User.objects.filter(username="alice").exists())

    @override_settings(
        PORTFOLIO_OWNER_USERNAME="bob", LEGAL_CONTACT_EMAIL="ops@example.com"
    )
    def test_an_account_the_operator_deletes_is_recorded_too(self):
        """The terms let the operator delete accounts in the admin, and a restore brings those
        back as well."""
        alice_id = self.alice.pk
        with self.captureOnCommitCallbacks(execute=True):
            User.objects.filter(pk=alice_id).delete()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(str(alice_id), mail.outbox[0].subject)

    @override_settings(
        PORTFOLIO_OWNER_USERNAME="bob", LEGAL_CONTACT_EMAIL="ops@example.com"
    )
    def test_a_mail_that_fails_does_not_fail_the_deletion(self):
        with (
            patch("spa.signals.send_mail", side_effect=SMTPException("down")),
            self.assertLogs("django.test", level="ERROR"),
        ):
            self._delete_account()
        self.assertFalse(User.objects.filter(username="alice").exists())

    def test_the_users_files_are_gone_from_disk(self):
        paths = [
            self.attachment.file.path,
            self.profile.avatar.path,
            self.profile.signature.path,
            self.block.image.path,
        ]
        for path in paths:
            self.assertTrue(Path(path).exists(), path)
        self._delete_account()
        for path in paths:
            self.assertFalse(Path(path).exists(), f"left on disk: {path}")

    def test_orphaned_files_from_earlier_uploads_are_gone_too(self):
        self.assertTrue(Path(self.old_signature).exists())
        self._delete_account()
        self.assertFalse(Path(self.old_signature).exists(), self.old_signature)

    def test_block_audio_and_video_no_row_points_at_are_gone_too(self):
        name = default_storage.save(
            f"portfolio/media/{self.alice.pk}/earlier.mp4", ContentFile(MP4)
        )
        path = default_storage.path(name)
        self._delete_account()
        self.assertFalse(Path(path).exists(), path)

    def test_another_users_files_survive(self):
        self._delete_account()
        self.assertTrue(Path(self.bobs_attachment.file.path).exists())

    def test_the_users_llm_logs_are_deleted_not_orphaned(self):
        """SET_NULL kept every prompt row alive, minus the name on it."""
        pk = self.alice.pk
        self._delete_account()
        self.assertFalse(LLMRequestLog.objects.filter(user_id=pk).exists())
        self.assertFalse(LLMRequestLog.objects.filter(user__isnull=True).exists())
        self.assertTrue(LLMRequestLog.objects.filter(user=self.bob).exists())

    def test_the_rows_cascade(self):
        pk = self.alice.pk
        self._delete_account()
        self.assertFalse(User.objects.filter(pk=pk).exists())
        self.assertFalse(PersonalityProfile.objects.filter(user_id=pk).exists())
        self.assertFalse(CvAttachment.objects.filter(user_id=pk).exists())
        self.assertFalse(PortfolioBlock.objects.filter(user_id=pk).exists())


@tag("files")
@override_settings(**own_media_roots())
class SingleDeleteRemovesTheFileTests(APITestCase):
    """The same promise at row level: deleting one upload deletes its file."""

    def setUp(self):
        self.alice = User.objects.create_user(username="alice", password="pw")
        self.client.force_login(self.alice)

    def test_deleting_an_attachment_deletes_its_pdf(self):
        att = CvAttachment.objects.create(
            user=self.alice, file=SimpleUploadedFile("z.pdf", PDF)
        )
        path = att.file.path
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.delete(f"/api/jac/attachments/{att.pk}/")
        self.assertEqual(r.status_code, 204)
        self.assertFalse(Path(path).exists(), path)

    def test_deleting_a_media_block_deletes_its_file_and_poster(self):
        block = PortfolioBlock.objects.create(
            user=self.alice,
            kind="media",
            media=SimpleUploadedFile("talk.mp4", MP4),
            image=_png("poster.png"),
        )
        paths = [block.media.path, block.image.path]
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.delete(f"/api/spa/portfolio/manage/blocks/{block.pk}/")
        self.assertEqual(r.status_code, 204)
        for path in paths:
            self.assertFalse(Path(path).exists(), path)

    def test_deleting_an_image_block_deletes_its_image(self):
        block = PortfolioBlock.objects.create(
            user=self.alice, kind="image", image=_png("b.png")
        )
        path = block.image.path
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.delete(f"/api/spa/portfolio/manage/blocks/{block.pk}/")
        self.assertEqual(r.status_code, 204)
        self.assertFalse(Path(path).exists(), path)
