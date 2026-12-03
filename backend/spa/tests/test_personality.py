"""Personality test suite (spa).

Covers the PersonalityProfile model (auto-creation, the letter rules, the dossier's staleness),
the anecdotes (model + CRUD API), the migration that turned the questionnaire's answers into
anecdotes, the PersonalityDistiller (it reads what the anecdotes show, never the stories), and the
personality API (read/patch + the dossier rebuild).

All LLM I/O is mocked — no live calls. Wrap only the deliberate error-path tests in _muted().
"""

import importlib
import logging
from contextlib import contextmanager
from unittest.mock import patch

from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APITestCase

from llm_connector.base import LLMTransportError, LLMUnavailable
from llm_connector.models import AiJob
from llm_connector.tasks import run_ai_job
from spa.distill import MAX_SAMPLE_LEN, PersonalityDistiller, StyleDistiller
from spa.models import (
    DEFAULT_STYLE_RULES,
    MAX_ANECDOTES,
    MAX_DOSSIER_LEN,
    MAX_STORY_LEN,
    MAX_STYLE_RULES_LEN,
    Anecdote,
    PersonalityProfile,
)

# Module names that start with a digit: no plain import.
_rule_migration = importlib.import_module(
    "spa.migrations.0006_personality_candidate_first"
)
_anecdote_migration = importlib.import_module("spa.migrations.0007_anecdotes")


@contextmanager
def _muted():
    """Silence logging inside the block — wrap ONLY the deliberate LLM error-path tests."""
    logging.disable(logging.CRITICAL)
    try:
        yield
    finally:
        logging.disable(logging.NOTSET)


def _anecdote(user, **kw):
    fields = {"title": "Soup kitchen", "story": "Saturdays at the soup kitchen."}
    return Anecdote.objects.create(user=user, **{**fields, **kw})


# ===========================================================================
# PersonalityProfile model
# ===========================================================================


class PersonalityProfileModelTests(TestCase):
    def test_auto_created_on_user_creation(self):
        user = User.objects.create_user("auto")
        self.assertTrue(PersonalityProfile.objects.filter(user=user).exists())

    def test_the_dossier_is_stale_when_what_the_anecdotes_show_changed(self):
        """Stale compares what the anecdotes show now with what they showed when the dossier
        was written, not timestamps. 2026-11-29: the personality and a `shows` line saved in
        one go, the anecdote a second later, flagged a dossier that already said it."""
        user = User.objects.create_user("stale")
        prof = PersonalityProfile.objects.get(user=user)
        self.assertFalse(prof.dossier_stale())  # nothing to write it from
        _anecdote(user, shows="")
        self.assertFalse(prof.dossier_stale())  # an anecdote that shows nothing yet
        told = _anecdote(user, shows="Turns up, every week.")
        self.assertTrue(prof.dossier_stale())  # never written

        prof.write_dossier("Reliable and warm.")
        prof.refresh_from_db()
        self.assertEqual(prof.dossier, "Reliable and warm.")
        self.assertIsNotNone(prof.dossier_updated_at)
        self.assertFalse(prof.dossier_stale())

        told.title = "Food bank"
        told.story = "Saturdays at the food bank."
        told.save()  # saved after it, showing the same
        self.assertFalse(prof.dossier_stale())

        told.shows = "Turns up, every week, and stays."
        told.save()
        self.assertTrue(prof.dossier_stale())  # shows something it doesn't say yet
        prof.write_dossier("Reliable, warm, stays.")
        self.assertFalse(prof.dossier_stale())

        told.delete()
        self.assertTrue(prof.dossier_stale())  # says what no anecdote shows any more

    def test_a_new_account_starts_with_the_voice_rules_and_every_check(self):
        prof = PersonalityProfile.objects.get(user=User.objects.create_user("open"))
        self.assertEqual(prof.style_rules, DEFAULT_STYLE_RULES)
        self.assertEqual(len(prof.style_rules.splitlines()), 2)  # dashes, "not X but Y"
        # The opening and the fit are jac's letter rules (rules/applications.md), not the
        # user's: in here they read as the user's word, which Claude breaks only on a yes.
        self.assertNotIn("Open with", prof.style_rules)
        self.assertNotIn("Let the evidence speak", prof.style_rules)
        # jac still checks both.
        self.assertTrue(prof.style_candidate_first)
        self.assertTrue(prof.style_no_fit_claims)

    def test_the_migration_adds_the_letter_rules_to_existing_accounts(self):
        """spa.0006: appended to the account's own rules, each once, and only where it fits.
        With the rules as that migration spelled them out: spa.0009 reworded the opening."""
        opening, fit = _rule_migration.OPENING_RULE, _rule_migration.FIT_RULE
        own, empty, has_it, half, full = (
            PersonalityProfile.objects.get(user=User.objects.create_user(name))
            for name in ("own", "empty", "has-it", "half", "full")
        )
        own.style_rules = "No exclamation marks."
        empty.style_rules = ""
        has_it.style_rules = f"{opening}\n{fit}"
        # Room for the opening rule and its line break, not for the fit rule after it.
        half_rules = "x" * (MAX_STYLE_RULES_LEN - len(opening) - 1)
        half.style_rules = half_rules
        full.style_rules = "x" * (MAX_STYLE_RULES_LEN - 10)
        for prof in (own, empty, has_it, half, full):
            prof.save()
        _rule_migration.add_rules(apps, None)
        for prof in (own, empty, has_it, half, full):
            prof.refresh_from_db()
        self.assertEqual(own.style_rules, f"No exclamation marks.\n{opening}\n{fit}")
        self.assertEqual(empty.style_rules, f"{opening}\n{fit}")
        self.assertEqual(has_it.style_rules, f"{opening}\n{fit}")  # once only
        self.assertEqual(half.style_rules, f"{half_rules}\n{opening}")
        self.assertEqual(full.style_rules, "x" * (MAX_STYLE_RULES_LEN - 10))

        _rule_migration.remove_rules(apps, None)
        own.refresh_from_db()
        self.assertEqual(own.style_rules, "No exclamation marks.")


def _basis_migration():
    """spa.0009, imported where it's used: a red test run has no such module yet."""
    return importlib.import_module("spa.migrations.0009_dossier_basis")


def _letter_rules_migration():
    """spa.0010, imported where it's used: a red test run has no such module yet."""
    return importlib.import_module("spa.migrations.0010_letter_rules_leave_style_rules")


class DossierBasisMigrationTests(TestCase):
    """spa.0009: a dossier written before it counts as written from today's anecdotes (each is
    a day old at most: spa.0007 cleared them all), and an opening rule an account still has
    word for word becomes the new one."""

    def test_a_written_dossier_is_current_after_the_migration(self):
        user = User.objects.create_user("written")
        _anecdote(user, shows="Turns up, every week.")
        PersonalityProfile.objects.filter(user=user).update(
            dossier="Reliable.", dossier_basis=""
        )
        prof = PersonalityProfile.objects.get(user=user)
        self.assertTrue(prof.dossier_stale())
        _basis_migration().stamp_dossiers(apps, None)
        prof.refresh_from_db()
        self.assertFalse(prof.dossier_stale())

    def test_an_unwritten_dossier_stays_unwritten(self):
        user = User.objects.create_user("unwritten")
        _anecdote(user, shows="Calm.")
        _basis_migration().stamp_dossiers(apps, None)
        self.assertTrue(PersonalityProfile.objects.get(user=user).dossier_stale())

    def test_the_old_opening_rule_becomes_the_new_one_where_it_is_unchanged(self):
        m = _basis_migration()
        self.assertEqual(m.NEW_OPENING_RULE, _letter_rules_migration().OPENING_RULE)
        self.assertEqual(m.OLD_OPENING_RULE, _rule_migration.OPENING_RULE)
        new, old, fit = m.NEW_OPENING_RULE, m.OLD_OPENING_RULE, _rule_migration.FIT_RULE
        verbatim, edited, none, full = (
            PersonalityProfile.objects.get(user=User.objects.create_user(name))
            for name in ("verbatim", "edited", "none", "full")
        )
        verbatim.style_rules = f"No exclamation marks.\n{old}\n{fit}"
        edited.style_rules = old.replace("plainly", "simply")
        none.style_rules = "No exclamation marks."
        # The new rule is longer: where it wouldn't fit, the old one stays.
        full.style_rules = "x" * (MAX_STYLE_RULES_LEN - len(old) - 1) + f"\n{old}"
        for prof in (verbatim, edited, none, full):
            prof.save()
        m.new_opening_rule(apps, None)
        for prof in (verbatim, edited, none, full):
            prof.refresh_from_db()
        self.assertEqual(verbatim.style_rules, f"No exclamation marks.\n{new}\n{fit}")
        self.assertEqual(edited.style_rules, old.replace("plainly", "simply"))
        self.assertEqual(none.style_rules, "No exclamation marks.")
        self.assertTrue(full.style_rules.endswith(old))

        m.old_opening_rule(apps, None)
        verbatim.refresh_from_db()
        self.assertEqual(verbatim.style_rules, f"No exclamation marks.\n{old}\n{fit}")


class AnecdoteModelTests(TestCase):
    def test_an_anecdote_is_vibe_only_until_someone_says_otherwise(self):
        """The safe default: a story nobody classified is never told."""
        a = _anecdote(User.objects.create_user("vibe"))
        self.assertEqual(a.use, Anecdote.Use.vibe)

    def test_they_go_with_the_account(self):
        user = User.objects.create_user("gone")
        _anecdote(user)
        user.delete()
        self.assertFalse(Anecdote.objects.exists())


class AnswersToAnecdotesTests(SimpleTestCase):
    """spa.0007: every answered question becomes a vibe-only anecdote, the question its title."""

    def test_each_answer_becomes_an_anecdote_titled_by_its_question(self):
        rows = _anecdote_migration.anecdotes_from_answers(
            {"flow": "  Building tools.  ", "admire": "", "orphan": "An answer."},
            {"flow": "What do you lose track of time doing?"},
        )
        self.assertEqual(
            rows,
            [
                {
                    "title": "What do you lose track of time doing?",
                    "story": "Building tools.",
                },
                {"title": "orphan", "story": "An answer."},
            ],
        )

    def test_a_long_question_is_clipped_to_a_title(self):
        (row,) = _anecdote_migration.anecdotes_from_answers(
            {"q": "x"}, {"q": "Why " * 100}
        )
        self.assertLessEqual(len(row["title"]), 120)
        self.assertTrue(row["title"].endswith("…"))

    def test_answers_that_arent_text_are_skipped(self):
        self.assertEqual(
            _anecdote_migration.anecdotes_from_answers({"a": None, "b": 5}, {}), []
        )


# ===========================================================================
# Distiller
# ===========================================================================


class PersonalityDistillerTests(TestCase):
    # `spa.distill.complete` is patched, so a sentinel executor suffices.

    def test_nothing_to_distil_skips_the_llm(self):
        with patch("spa.distill.complete") as m:
            self.assertEqual(PersonalityDistiller([], executor=object()).distill(), "")
            self.assertEqual(
                PersonalityDistiller(["  "], executor=object()).distill(), ""
            )
        m.assert_not_called()

    def test_the_prompt_holds_what_the_anecdotes_show_and_asks_for_no_facts(self):
        with patch("spa.distill.complete", return_value="  A sketch.  ") as m:
            out = PersonalityDistiller(
                ["Cares for the people around her.", "Seeks out hard walks."],
                executor=object(),
            ).distill()
        self.assertEqual(out, "A sketch.")
        prompt = m.call_args.kwargs["prompt"]
        self.assertIn("- Cares for the people around her.", prompt)
        self.assertIn("- Seeks out hard walks.", prompt)
        self.assertIn("no facts", prompt)

    def test_the_prompt_asks_for_sentences_a_stranger_understands(self):
        """2026-11-29: "formed his convictions early, under pressure" only made sense next to
        the story it came from."""
        prompt = PersonalityDistiller(["Calm."], executor=object())._prompt()
        self.assertIn("never heard the stories", prompt)

    def test_the_style_prompt_quotes_nothing_and_keeps_the_samples_language(self):
        """The old style quoted the sample's phrases and named its topics: the prompt asked
        for "characteristic turns of phrase"."""
        prompt = StyleDistiller("Ein Brief.", executor=object())._prompt()
        self.assertNotIn("turns of phrase", prompt)
        self.assertIn("never quote", prompt)
        self.assertIn("in the sample's language", prompt)

    def test_failure_returns_empty(self):
        with _muted(), patch("spa.distill.complete", side_effect=RuntimeError("x")):
            self.assertEqual(
                PersonalityDistiller(["Calm."], executor=object()).distill(), ""
            )

    def test_an_outage_reaches_the_job(self):
        """Swallowed, a rebuild with the model server gone ends `done`, and the page toasts
        "Dossier rebuilt" with nothing rebuilt."""
        rungs = (
            PersonalityDistiller(["Calm."], executor=object()),
            StyleDistiller("A writing sample.", executor=object()),
        )
        gone = (
            LLMTransportError("down"),
            LLMUnavailable("down"),
            SoftTimeLimitExceeded(),
        )
        for rung in rungs:
            for exc in gone:
                with (
                    self.subTest(rung=type(rung).__name__, exc=type(exc).__name__),
                    patch("spa.distill.complete", side_effect=exc),
                    self.assertRaises(type(exc)),
                ):
                    rung.distill()


# ===========================================================================
# Personality API (dossier + rebuild)
# ===========================================================================


class PersonalityAPITests(APITestCase):
    URL = "/api/spa/personality/"

    def setUp(self):
        self.user = User.objects.create_user("api")
        self.client.force_authenticate(self.user)

    def test_get_has_the_dossier_and_no_questionnaire(self):
        r = self.client.get(self.URL)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["dossier"], "")
        self.assertFalse(r.data["dossier_stale"])
        for gone in ("answers", "questions", "answers_updated_at", "dossier_built_at"):
            self.assertNotIn(gone, r.data)

    def test_the_dossier_is_the_users_to_edit(self):
        r = self.client.patch(
            self.URL, {"dossier": "  Calm and curious.  "}, format="json"
        )
        self.assertEqual(r.status_code, 200, r.data)
        prof = PersonalityProfile.objects.get(user=self.user)
        self.assertEqual(prof.dossier, "Calm and curious.")
        self.assertIsNotNone(prof.dossier_updated_at)
        self.assertFalse(r.data["dossier_stale"])

    def test_writing_the_dossier_on_the_page_makes_it_current(self):
        _anecdote(self.user, shows="Calm.")
        self.assertTrue(self.client.get(self.URL).data["dossier_stale"])
        r = self.client.patch(self.URL, {"dossier": "Calm."}, format="json")
        self.assertFalse(r.data["dossier_stale"])

    def test_the_dossier_is_capped(self):
        r = self.client.patch(
            self.URL, {"dossier": "x" * (MAX_DOSSIER_LEN + 1)}, format="json"
        )
        self.assertEqual(r.status_code, 400)

    def test_an_unrelated_save_leaves_the_dossier_stamp_alone(self):
        self.client.patch(self.URL, {"letter_tone": "formal"}, format="json")
        prof = PersonalityProfile.objects.get(user=self.user)
        self.assertIsNone(prof.dossier_updated_at)

    # The rebuild view resolves an executor from optional body {provider, model};
    # `spa.views.resolve_executor` is the patch target.

    def _rebuild(self, llm_answer, **body):
        """POST (202 + a queued job), run the job, read it the way the page does."""
        with (
            patch("spa.views.resolve_executor"),
            patch("llm_connector.tasks.run_ai_job"),
        ):
            r = self.client.post(f"{self.URL}rebuild/", body, format="json")
        self.assertEqual(r.status_code, 202, r.data)
        with (
            patch("spa.ai_jobs.resolve_executor", return_value=object()),
            patch("spa.distill.complete", return_value=llm_answer) as m,
        ):
            run_ai_job(str(r.data["id"]))
        self.prompt = m.call_args.kwargs["prompt"] if m.call_args else ""
        return self.client.get(f"/api/llm/jobs/{r.data['id']}/").data

    def test_the_rebuild_writes_the_dossier_from_what_the_anecdotes_show(self):
        _anecdote(self.user, story="Cared for my grandmother.", shows="Cares, stays.")
        job = self._rebuild("Fresh dossier.")
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["result"], {"dossier": "Fresh dossier."})
        prof = PersonalityProfile.objects.get(user=self.user)
        self.assertEqual(prof.dossier, "Fresh dossier.")
        self.assertIn("Cares, stays.", self.prompt)
        self.assertNotIn("grandmother", self.prompt)  # the story itself never goes in

    def test_a_rebuild_that_comes_back_empty_keeps_the_dossier(self):
        PersonalityProfile.objects.filter(user=self.user).update(dossier="Kept.")
        _anecdote(self.user, shows="Calm.")
        job = self._rebuild("")
        self.assertEqual(job["result"], {"dossier": ""})
        self.assertEqual(
            PersonalityProfile.objects.get(user=self.user).dossier, "Kept."
        )

    def test_a_rebuild_needs_an_anecdote_that_shows_something(self):
        _anecdote(self.user, shows="")
        with patch("spa.views.resolve_executor"):
            r = self.client.post(f"{self.URL}rebuild/", {}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("detail", r.data)

    def test_the_style_is_described_from_a_sample_that_isnt_kept(self):
        job = self._rebuild(
            "Short sentences.", kind="style", sample="A few paragraphs I wrote."
        )
        self.assertEqual(job["result"], {"dossier": "Short sentences."})
        prof = PersonalityProfile.objects.get(user=self.user)
        self.assertEqual(prof.style_dossier, "Short sentences.")
        self.assertIsNotNone(prof.style_updated_at)
        self.assertIn("A few paragraphs I wrote.", self.prompt)
        self.assertNotIn("sample", AiJob.objects.get(pk=job["id"]).payload)
        self.assertFalse(hasattr(prof, "writing_sample"))

    def test_a_style_rebuild_needs_a_sample(self):
        for body in ({"kind": "style"}, {"kind": "style", "sample": "  "}):
            with self.subTest(body=body), patch("spa.views.resolve_executor"):
                r = self.client.post(f"{self.URL}rebuild/", body, format="json")
                self.assertEqual(r.status_code, 400)
                self.assertIn("sample", r.data)

    def test_a_sample_is_capped(self):
        with patch("spa.views.resolve_executor"):
            r = self.client.post(
                f"{self.URL}rebuild/",
                {"kind": "style", "sample": "x" * (MAX_SAMPLE_LEN + 1)},
                format="json",
            )
        self.assertEqual(r.status_code, 400)
        self.assertIn("sample", r.data)

    def test_the_style_is_the_users_to_edit(self):
        r = self.client.patch(
            self.URL, {"style_dossier": " Short sentences. "}, format="json"
        )
        self.assertEqual(r.status_code, 200, r.data)
        prof = PersonalityProfile.objects.get(user=self.user)
        self.assertEqual(prof.style_dossier, "Short sentences.")
        self.assertIsNotNone(prof.style_updated_at)
        for gone in ("writing_sample", "sample_updated_at", "style_built_at"):
            self.assertNotIn(gone, r.data)

    def test_rebuild_maps_executor_error_to_400(self):
        from llm_connector.conf import ExecutorError

        with patch(
            "spa.views.resolve_executor",
            side_effect=ExecutorError("No executor available."),
        ):
            r = self.client.post(f"{self.URL}rebuild/")
        self.assertEqual(r.status_code, 400)
        self.assertIn("provider", r.data)

    def test_rebuild_with_a_body_that_isnt_an_object_is_a_400(self):
        r = self.client.post(
            f"{self.URL}rebuild/", "[1, 2]", content_type="application/json"
        )
        self.assertEqual(r.status_code, 400)

    def test_rebuild_with_a_provider_that_isnt_text_is_a_400(self):
        r = self.client.post(f"{self.URL}rebuild/", {"provider": 5}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("provider", r.data)

    def test_the_questionnaire_is_gone(self):
        self.assertEqual(self.client.get(f"{self.URL}questions/").status_code, 404)


# ===========================================================================
# Anecdote CRUD API
# ===========================================================================


class AnecdoteAPITests(APITestCase):
    LIST = "/api/spa/personality/anecdotes/"

    def setUp(self):
        self.user = User.objects.create_user("aapi")
        self.client.force_authenticate(self.user)

    def _detail(self, pk):
        return f"{self.LIST}{pk}/"

    def test_list_shows_only_the_users_own(self):
        mine = _anecdote(self.user)
        _anecdote(User.objects.create_user("other"))
        r = self.client.get(self.LIST)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([a["id"] for a in r.data], [mine.pk])
        self.assertEqual(
            set(r.data[0]),
            {
                "id",
                "title",
                "story",
                "shows",
                "use",
                "fits_when",
                "created_at",
                "updated_at",
            },
        )

    def test_create_trims_and_starts_vibe_only(self):
        r = self.client.post(
            self.LIST,
            {
                "title": " Grandmother ",
                "story": " I cared for her. ",
                "shows": " Cares. ",
            },
            format="json",
        )
        self.assertEqual(r.status_code, 201, r.data)
        a = Anecdote.objects.get(pk=r.data["id"])
        self.assertEqual(
            (a.title, a.story, a.shows), ("Grandmother", "I cared for her.", "Cares.")
        )
        self.assertEqual(a.use, Anecdote.Use.vibe)
        self.assertEqual(a.user, self.user)

    def test_a_title_and_a_story_are_required(self):
        for body in ({"story": "x"}, {"title": "x"}, {"title": " ", "story": "x"}):
            with self.subTest(body=body):
                self.assertEqual(
                    self.client.post(self.LIST, body, format="json").status_code, 400
                )

    def test_a_story_says_when_it_fits(self):
        r = self.client.post(
            self.LIST,
            {"title": "Highlands", "story": "I walked the trail.", "use": "story"},
            format="json",
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("fits_when", r.data)
        a = _anecdote(self.user)
        r = self.client.patch(self._detail(a.pk), {"use": "story"}, format="json")
        self.assertEqual(r.status_code, 400)
        r = self.client.patch(
            self._detail(a.pk),
            {"use": "story", "fits_when": "Social sector, food banks, kitchens."},
            format="json",
        )
        self.assertEqual(r.status_code, 200, r.data)
        a.refresh_from_db()
        self.assertEqual(a.use, Anecdote.Use.story)

    def test_the_story_is_capped(self):
        r = self.client.post(
            self.LIST,
            {"title": "Long", "story": "x" * (MAX_STORY_LEN + 1)},
            format="json",
        )
        self.assertEqual(r.status_code, 400)

    def test_the_number_of_anecdotes_is_capped(self):
        Anecdote.objects.bulk_create(
            [
                Anecdote(user=self.user, title=f"a{i}", story="x")
                for i in range(MAX_ANECDOTES)
            ]
        )
        r = self.client.post(
            self.LIST, {"title": "one more", "story": "x"}, format="json"
        )
        self.assertEqual(r.status_code, 400)

    def test_delete_own(self):
        a = _anecdote(self.user)
        self.assertEqual(self.client.delete(self._detail(a.pk)).status_code, 204)
        self.assertFalse(Anecdote.objects.exists())

    def test_cannot_touch_another_users_anecdote(self):
        theirs = _anecdote(User.objects.create_user("stranger"))
        self.assertEqual(self.client.delete(self._detail(theirs.pk)).status_code, 404)
        r = self.client.patch(self._detail(theirs.pk), {"title": "mine"}, format="json")
        self.assertEqual(r.status_code, 404)


class LetterRulesMigrationTests(TestCase):
    """spa.0010: jac's opening and fit rules leave the style rules where an account has them
    word for word, as lines of their own. The user's own rules, and a copy they edited, stay."""

    def test_jacs_letter_rules_leave_the_style_rules(self):
        m = _letter_rules_migration()
        self.assertEqual(m.STORY_OPENING_RULE, _rule_migration.OPENING_RULE)
        self.assertEqual(m.OPENING_RULE, _basis_migration().NEW_OPENING_RULE)
        self.assertEqual(m.FIT_RULE, _rule_migration.FIT_RULE)
        opening, fit = m.OPENING_RULE, m.FIT_RULE
        edited_opening = opening.replace("plainly", "simply")
        default, own, story, edited, untouched = (
            PersonalityProfile.objects.get(user=User.objects.create_user(name))
            for name in ("default", "own", "story", "edited", "untouched")
        )
        default.style_rules = f"{DEFAULT_STYLE_RULES}\n{opening}\n{fit}"
        own.style_rules = (
            f"No exclamation marks.\n{opening}\nNever say passionate.\n{fit}"
        )
        story.style_rules = f"{m.STORY_OPENING_RULE}\n{fit}"  # spa.0009 had no room
        edited.style_rules = f"{edited_opening}\n{fit}"
        untouched.style_rules = "No exclamation marks."
        for prof in (default, own, story, edited, untouched):
            prof.save()
        m.remove_rules(apps, None)
        for prof in (default, own, story, edited, untouched):
            prof.refresh_from_db()
        self.assertEqual(default.style_rules, DEFAULT_STYLE_RULES)
        self.assertEqual(
            own.style_rules, "No exclamation marks.\nNever say passionate."
        )
        self.assertEqual(story.style_rules, "")
        self.assertEqual(edited.style_rules, edited_opening)  # theirs now
        self.assertEqual(untouched.style_rules, "No exclamation marks.")
