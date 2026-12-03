"""View-layer tests: generation-run create/read/cancel, application auto-run,
chat/rewrite executor plumbing, and the pinned-entries API.

Target API = `[backend]-pipeline-single-executor` and `[backend]-entry-pins`.
Celery is always mocked (apply_async must return a STRING id — a Mock poisons
the task_id CharField); the tower probe is mocked wherever resolution consults it.
"""

import base64
import io
import json
import re
import threading
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import redis
from asgiref.sync import async_to_sync
from django.conf import settings as dj_settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from kombu.exceptions import OperationalError
from rest_framework.test import APIClient, APITestCase

from jac import mcp
from jac import views as jac_views
from jac.career_changes import FIELDS, LISTS
from jac.career_export import export_career
from jac.career_import import (
    ENTRY_MODELS,
    import_career,
    load_sample_career,
    wipe_career,
)
from jac.coach import mint_coach_link
from jac.llm_prompts import LetterChat, ParagraphRewrite
from jac.models import (
    AccessToken,
    ApplicationLayout,
    CareerChange,
    Certification,
    CoachLink,
    CoachVisit,
    CvAttachment,
    DailyGenerationCount,
    Domain,
    Education,
    GenerationRun,
    Job,
    JobApplication,
    JobPostAddress,
    JobPosting,
    Language,
    Location,
    Mode,
    Project,
    Skill,
)
from jac.queues import (
    count_generations,
    daily_generation_cap,
    generation_budget_left,
    queue_report,
    runs_ahead,
)
from jac.serializers import MAX_POSTING_CHARS
from jac.style import style_rules
from jac.tokens import mint_token
from llm_connector.catalog import default_model
from llm_connector.executor import Executor
from llm_connector.models import AiJob, LLMConfig
from llm_connector.tasks import run_ai_job
from llm_connector.tests._helpers import ANTHROPIC_MODELS
from lukehirsch.test_media import own_media_roots
from spa.models import Anecdote, PersonalityProfile, PortfolioBlock, PortfolioLink
from spa.portfolio import (
    portfolio_home_url,
    public_portfolio_url,
    standard_page,
    standard_page_url,
)

from ._helpers import TEST_HIRSCHAI, make_application, make_user, queued_jobs

RUNS_URL = "/api/jac/generations/"
APPS_URL = "/api/jac/applications/"

# The chat throttle test's REST_FRAMEWORK: the live dict + a tiny llm-chat rate.
THROTTLED_RF = {
    **dj_settings.REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {"llm-chat": "2/min"},
}
CHAT_ONCE_A_DAY = {
    **dj_settings.REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {"llm-chat": "20/min", "llm-chat-daily": "1/day"},
}


def _stream_body(response) -> str:
    """The body of an async streaming response (what daphne iterates, chunk by chunk)."""

    async def collect():
        return b"".join([part async for part in response.streaming_content])

    return async_to_sync(collect)().decode()


def _mock_enqueue(mock_task):
    mock_task.apply_async.return_value.id = "task-123"


@override_settings(HIRSCHAI=TEST_HIRSCHAI)
class GenerationRunCreateTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        cache.clear()  # scoped-throttle history lives in the default cache

    def _post(self, **body):
        payload = {"job_application": self.application.pk, **body}
        with patch("jac.views.generate_run") as task:
            _mock_enqueue(task)
            response = self.client.post(RUNS_URL, payload, format="json")
        return response, task

    def _anthropic_row(self, *, consent=True, models=ANTHROPIC_MODELS):
        row = LLMConfig(user=self.user, provider="anthropic", models=models)
        row.api_key = "sk-a"
        if consent:
            row.transfer_consent_at = timezone.now()
        row.save()
        return row

    def test_hirschai_standard_run_is_created_and_enqueued(self):
        response, task = self._post(provider="ollama")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["mode"], Mode.standard)
        self.assertEqual(response.data["provider"], "ollama")
        self.assertEqual(response.data["model"], "")
        task.apply_async.assert_called_once()
        run = GenerationRun.objects.get(pk=response.data["id"])
        self.assertEqual(run.task_id, "task-123")

    def test_blank_mode_coerces_to_standard(self):
        response, _ = self._post(provider="ollama", mode="")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["mode"], Mode.standard)

    def test_manual_mode_is_rejected(self):
        response, task = self._post(provider="ollama", mode="manual")
        self.assertEqual(response.status_code, 400)
        task.apply_async.assert_not_called()

    def test_high_on_hirschai_is_rejected(self):
        # high is commercial-only — explicit 400, never a silent degrade.
        response, _ = self._post(provider="ollama", mode="high")
        self.assertEqual(response.status_code, 400)

    def test_unknown_provider_is_rejected(self):
        response, _ = self._post(provider="google")
        self.assertEqual(response.status_code, 400)

    def test_commercial_without_key_is_rejected(self):
        response, _ = self._post(provider="anthropic")
        self.assertEqual(response.status_code, 400)

    def test_a_key_without_consent_is_rejected_and_queues_nothing(self):
        self._anthropic_row(consent=False)
        response, task = self._post(provider="anthropic", mode="high")
        self.assertEqual(response.status_code, 400)
        self.assertIn("agree to the transfer", str(response.data["provider"]))
        task.apply_async.assert_not_called()
        self.assertFalse(GenerationRun.objects.exists())

    def test_commercial_run_gets_the_keys_default_model(self):
        self._anthropic_row()
        response, _ = self._post(provider="anthropic", mode="high")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["mode"], Mode.high)
        self.assertEqual(
            response.data["model"], default_model("anthropic", ANTHROPIC_MODELS)
        )

    def test_unknown_model_is_rejected(self):
        self._anthropic_row()
        response, _ = self._post(provider="anthropic", model="gpt-4o")
        self.assertEqual(response.status_code, 400)

    def test_a_key_without_a_model_list_is_a_400_that_names_the_fix(self):
        self._anthropic_row(models=[])
        response, task = self._post(provider="anthropic")
        self.assertEqual(response.status_code, 400)
        self.assertIn("press Check", str(response.data["provider"]))
        task.apply_async.assert_not_called()

    def test_blank_provider_resolves_the_default_executor(self):
        response, _ = self._post()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["provider"], "ollama")

    def test_a_blank_provider_cant_pick_the_model_servers_model(self):
        response, _ = self._post(model="sneaky-model")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["provider"], "ollama")
        self.assertEqual(response.data["model"], "")

    def test_a_hirschai_run_goes_to_the_model_servers_lane(self):
        _, task = self._post()
        self.assertEqual(task.apply_async.call_args.kwargs["queue"], "jac-ai")

    def test_a_commercial_run_never_waits_behind_the_model_server(self):
        self._anthropic_row()
        _, task = self._post(provider="anthropic")
        self.assertEqual(task.apply_async.call_args.kwargs["queue"], "jac-cloud")

    def test_a_broker_that_refuses_fails_the_run_with_a_message(self):
        with patch("jac.views.generate_run") as task:
            task.apply_async.side_effect = OperationalError("connection refused")
            with self.assertLogs("jac.views", level="ERROR"):
                response = self.client.post(
                    RUNS_URL, {"job_application": self.application.pk}, format="json"
                )
        self.assertEqual(response.status_code, 201)
        run = GenerationRun.objects.get(pk=response.data["id"])
        self.assertEqual(run.status, GenerationRun.Status.failed)
        self.assertIn("queue", run.error)
        self.assertNotIn("refused", run.error)

    def test_foreign_application_is_rejected(self):
        theirs = make_application(self.other)
        with patch("jac.views.generate_run") as task:
            _mock_enqueue(task)
            response = self.client.post(
                RUNS_URL,
                {"job_application": theirs.pk, "provider": "ollama"},
                format="json",
            )
        self.assertEqual(response.status_code, 400)


class GenerationRunReadTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")
        cls.application = make_application(cls.user)
        cls.gen_run = GenerationRun.objects.create(
            job_application=cls.application,
            mode=Mode.high,
            provider="anthropic",
            model="claude-sonnet-5",
        )
        GenerationRun.objects.create(job_application=make_application(cls.other))

    def setUp(self):
        self.client.force_login(self.user)

    def test_detail_shape_names_the_executor(self):
        r = self.client.get(f"{RUNS_URL}{self.gen_run.pk}/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            set(r.data),
            {
                "id",
                "job_application",
                "status",
                "stage",
                "error",
                "result",
                "mode",
                "provider",
                "model",
                "params",
                "letter_tone",
                "letter_focus",
                "posting_title",
                "queue_ahead",
                "created_at",
                "updated_at",
            },
        )
        self.assertEqual(r.data["provider"], "anthropic")
        self.assertEqual(r.data["model"], "claude-sonnet-5")

    def test_list_is_owner_scoped(self):
        r = self.client.get(RUNS_URL)
        self.assertEqual([row["id"] for row in r.data["results"]], [self.gen_run.pk])


CREATE_ONCE_A_MINUTE = {
    **dj_settings.REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {"application-create": "1/min"},
}


class ApplicationLimitTests(APITestCase):
    """Every account can write these, and until now only nginx's 12 MB bounded them. The numbers are
    far above any real application: a two-page CV's content is a few KB."""

    def setUp(self):
        self.user = make_user()
        self.application = make_application(self.user)
        self.client.force_login(self.user)
        cache.clear()  # scoped-throttle history lives in the default cache

    def _patch(self, **fields):
        return self.client.patch(
            f"{APPS_URL}{self.application.pk}/", fields, format="json"
        )

    def test_text_over_its_cap_is_refused(self):
        for field, cap in (("cover_letter", 20_000), ("notes", 20_000)):
            with self.subTest(field):
                r = self._patch(**{field: "x" * (cap + 1)})
                self.assertEqual(r.status_code, 400)
                self.assertIn(field, r.data)

    def test_json_over_its_cap_is_refused(self):
        for field in ("cv_content", "letter_meta"):
            with self.subTest(field):
                r = self._patch(**{field: {"subject": "x" * (256 * 1024)}})
                self.assertEqual(r.status_code, 400)
                self.assertIn(field, r.data)

    def test_real_sizes_pass(self):
        r = self._patch(cover_letter="x" * 20_000, notes="x" * 20_000)
        self.assertEqual(r.status_code, 200)
        r = self._patch(
            letter_meta={"subject": "Application", "salutation": "Dear team,"}
        )
        self.assertEqual(r.status_code, 200)

    @override_settings(REST_FRAMEWORK=CREATE_ONCE_A_MINUTE)
    def test_creating_applications_is_throttled(self):
        """The daily cap only counts runs: past it, an application still gets created."""
        with patch("jac.views.generate_run") as task:
            _mock_enqueue(task)
            first = self.client.post(APPS_URL, {"posting_text": "One."}, format="json")
            second = self.client.post(APPS_URL, {"posting_text": "Two."}, format="json")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 429)


class GenerationRunCancelTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        # A cancel reports the runs before it. Unpatched, that queues a real task on the dev broker.
        patcher = patch("jac.views.notify_when_drained")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_cancel_revokes_and_fails_a_pending_run(self):
        run = GenerationRun.objects.create(
            job_application=self.application, task_id="task-9"
        )
        with patch("jac.views.celery_current_app") as celery:
            r = self.client.post(f"{RUNS_URL}{run.pk}/cancel/")
        self.assertEqual(r.status_code, 200)
        celery.control.revoke.assert_called_once_with("task-9", terminate=True)
        run.refresh_from_db()
        self.assertEqual(run.status, GenerationRun.Status.failed)
        self.assertEqual(run.error, "cancelled by user")

    def test_cancel_of_a_finished_run_is_idempotent(self):
        run = GenerationRun.objects.create(
            job_application=self.application, status=GenerationRun.Status.done
        )
        r = self.client.post(f"{RUNS_URL}{run.pk}/cancel/")
        self.assertEqual(r.status_code, 200)
        run.refresh_from_db()
        self.assertEqual(run.status, GenerationRun.Status.done)


@override_settings(HIRSCHAI=TEST_HIRSCHAI)
class ApplicationBatchTests(APITestCase):
    """Paste several postings, leave, get one mail: one wake, several runs."""

    URL = f"{APPS_URL}batch/"

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()

    def setUp(self):
        self.client.force_login(self.user)

    def _post(self, postings, **body):
        with patch("jac.views.generate_run") as task:
            _mock_enqueue(task)
            r = self.client.post(
                self.URL, {"postings": postings, **body}, format="json"
            )
        return r, task

    def test_each_posting_gets_an_application_and_a_queued_run(self):
        r, task = self._post(["We need a cook.", "We need a pilot."])
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(len(r.data), 2)
        self.assertEqual(task.apply_async.call_count, 2)
        runs = GenerationRun.objects.filter(job_application__user=self.user)
        self.assertEqual(runs.count(), 2)
        self.assertTrue(all(run.task_id == "task-123" for run in runs))

    def test_it_uses_the_named_executor_and_its_lane(self):
        row = LLMConfig(user=self.user, provider="anthropic", models=ANTHROPIC_MODELS)
        row.api_key = "sk-a"
        row.transfer_consent_at = timezone.now()
        row.save()
        r, task = self._post(["We need a cook."], provider="anthropic")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(task.apply_async.call_args.kwargs["queue"], "jac-cloud")

    def test_an_unknown_executor_is_a_400_and_creates_nothing(self):
        r, _ = self._post(["We need a cook."], provider="anthropic")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(GenerationRun.objects.exists())

    def test_too_many_at_once_is_a_400(self):
        r, _ = self._post(["x"] * (dj_settings.GENERATION_BATCH_MAX + 1))
        self.assertEqual(r.status_code, 400)

    def test_a_blank_posting_creates_nothing(self):
        r, _ = self._post(["We need a cook.", "   "])
        self.assertEqual(r.status_code, 400)
        self.assertFalse(GenerationRun.objects.exists())

    @patch("jac.views.generation_budget_left", return_value=1)
    def test_all_of_them_fit_todays_budget_or_none_starts(self, _left):
        r, task = self._post(["We need a cook.", "We need a pilot."])
        self.assertEqual(r.status_code, 429)
        self.assertIn("1", r.data["detail"])
        task.apply_async.assert_not_called()
        self.assertFalse(GenerationRun.objects.exists())


@override_settings(HIRSCHAI=TEST_HIRSCHAI)
class GenerationBudgetTests(APITestCase):
    """One daily number, however a run gets started: the throttle only sees the generations
    endpoint, so an auto-run per new application used to walk around it. And it's a counter of its
    own: run rows leave with their application, so create + delete in a loop used to be free."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        cache.clear()  # the generations endpoint's throttle history
        self.addCleanup(cache.clear)

    def _post(self, url, body):
        with patch("jac.views.generate_run") as task:
            _mock_enqueue(task)
            return self.client.post(url, body, format="json")

    def test_every_way_to_start_a_run_spends_the_budget(self):
        cap = daily_generation_cap()
        self.assertEqual(generation_budget_left(self.user), cap)
        self._post(APPS_URL, {"posting_text": "A cook."})
        self.assertEqual(generation_budget_left(self.user), cap - 1)
        self._post(RUNS_URL, {"job_application": self.application.pk})
        self.assertEqual(generation_budget_left(self.user), cap - 2)
        self._post(f"{APPS_URL}batch/", {"postings": ["A cook.", "A pilot."]})
        self.assertEqual(generation_budget_left(self.user), cap - 4)

    def test_deleting_the_application_gives_nothing_back(self):
        r = self._post(APPS_URL, {"posting_text": "A cook."})
        with patch("jac.views.celery_current_app"):
            deleted = self.client.delete(f"{APPS_URL}{r.data['id']}/")
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(GenerationRun.objects.exists())
        self.assertEqual(generation_budget_left(self.user), daily_generation_cap() - 1)

    @patch("jac.queues.daily_generation_cap", return_value=2)
    def test_a_create_and_delete_loop_runs_out(self, _cap):
        started = 0
        for _ in range(3):
            with (
                patch("jac.views.generate_run") as task,
                patch("jac.views.celery_current_app"),
            ):
                _mock_enqueue(task)
                r = self.client.post(
                    APPS_URL, {"posting_text": "A cook."}, format="json"
                )
                self.client.delete(f"{APPS_URL}{r.data['id']}/")
            started += task.apply_async.call_count
        self.assertEqual(started, 2)

    @patch("jac.queues.daily_generation_cap", return_value=1)
    def test_a_refused_batch_spends_nothing(self, _cap):
        r = self._post(f"{APPS_URL}batch/", {"postings": ["A cook.", "A pilot."]})
        self.assertEqual(r.status_code, 429)
        self.assertEqual(generation_budget_left(self.user), 1)

    def test_yesterdays_count_and_other_peoples_dont_matter(self):
        yesterday = timezone.now().date() - timedelta(days=1)
        DailyGenerationCount.objects.create(user=self.user, day=yesterday, count=999)
        count_generations(make_user("bob"), 999)
        self.assertEqual(generation_budget_left(self.user), daily_generation_cap())

    def test_one_row_per_user_per_day(self):
        count_generations(self.user)
        count_generations(self.user, 2)
        row = DailyGenerationCount.objects.get(user=self.user)
        self.assertEqual(row.count, 3)
        self.assertEqual(row.day, timezone.now().date())

    @patch("jac.views.generation_budget_left", return_value=0)
    def test_over_the_cap_a_new_application_gets_no_auto_run(self, _left):
        with patch("jac.views.generate_run") as task:
            r = self.client.post(APPS_URL, {"posting_text": "A cook."}, format="json")
        self.assertEqual(r.status_code, 201)
        task.apply_async.assert_not_called()
        self.assertFalse(GenerationRun.objects.exists())

    @patch("jac.views.generation_budget_left", return_value=0)
    def test_over_the_cap_a_new_run_is_refused(self, _left):
        with patch("jac.views.generate_run") as task:
            r = self.client.post(
                RUNS_URL, {"job_application": self.application.pk}, format="json"
            )
        self.assertEqual(r.status_code, 429)
        task.apply_async.assert_not_called()


class GenerationBudgetRaceTests(TransactionTestCase):
    """The last slot, wanted by two requests at once. `atomic()` alone doesn't serialise them on
    Postgres: under READ COMMITTED both read the same count, so the cap needs the row lock. Each
    request waits for the other right after reading the budget. Without the lock both get there
    and both see the slot; with it, the second can't read until the first has committed."""

    # How long the request holding the lock waits for one that can't come.
    WAIT_S = 0.3

    def setUp(self):
        cache.clear()  # the generations endpoint's throttle history
        self.addCleanup(cache.clear)
        self.user = make_user()
        self.application = make_application(self.user)
        DailyGenerationCount.objects.create(
            user=self.user, day=timezone.now().date(), count=daily_generation_cap() - 1
        )

    def _race(self, url, body):
        """POST `body` to `url` from two threads at once. Returns their status codes, sorted."""
        barrier = threading.Barrier(2)

        def read_then_wait(user):
            left = generation_budget_left(user)
            try:
                barrier.wait(timeout=self.WAIT_S)
            except threading.BrokenBarrierError:
                pass
            return left

        statuses = []

        def post():
            client = APIClient()
            client.force_authenticate(self.user)
            try:
                statuses.append(client.post(url, body, format="json").status_code)
            finally:
                connection.close()  # this thread's own connection

        with (
            patch("jac.views.generation_budget_left", read_then_wait),
            patch("jac.views.generate_run") as task,
        ):
            _mock_enqueue(task)
            threads = [threading.Thread(target=post) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
        return sorted(statuses)

    def _assert_the_last_slot_went_once(self):
        self.assertEqual(GenerationRun.objects.count(), 1)
        self.assertEqual(
            DailyGenerationCount.objects.get(user=self.user).count,
            daily_generation_cap(),
        )

    def test_two_new_runs(self):
        statuses = self._race(RUNS_URL, {"job_application": self.application.pk})
        self.assertEqual(statuses, [201, 429])
        self._assert_the_last_slot_went_once()

    def test_two_new_applications(self):
        # Both applications stand; one run waits for a click.
        statuses = self._race(APPS_URL, {"posting_text": "A cook."})
        self.assertEqual(statuses, [201, 201])
        self._assert_the_last_slot_went_once()

    def test_two_batches(self):
        statuses = self._race(f"{APPS_URL}batch/", {"postings": ["A cook."]})
        self.assertEqual(statuses, [201, 429])
        self._assert_the_last_slot_went_once()


class ApplicationDeleteTests(APITestCase):
    """The runs leave with the application. A task still computing would go on for nobody."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.application = make_application(cls.user)
        cls.url = f"{APPS_URL}{cls.application.pk}/"

    def setUp(self):
        self.client.force_login(self.user)

    def _run(self, task_id, status=GenerationRun.Status.pending):
        return GenerationRun.objects.create(
            job_application=self.application, task_id=task_id, status=status
        )

    def test_it_revokes_the_tasks_of_active_runs_only(self):
        self._run("queued")
        self._run("computing", GenerationRun.Status.running)
        self._run("finished", GenerationRun.Status.done)
        self._run("")  # the broker refused it: there is no task
        with patch("jac.views.celery_current_app") as celery:
            r = self.client.delete(self.url)
        self.assertEqual(r.status_code, 204)
        revoked = {call.args[0] for call in celery.control.revoke.call_args_list}
        self.assertEqual(revoked, {"queued", "computing"})
        self.assertFalse(GenerationRun.objects.exists())

    def test_a_broker_hiccup_doesnt_stop_the_delete(self):
        self._run("queued")
        with (
            patch("jac.views.celery_current_app") as celery,
            self.assertLogs("jac.views", level="WARNING"),
        ):
            celery.control.revoke.side_effect = OSError("down")
            r = self.client.delete(self.url)
        self.assertEqual(r.status_code, 204)


class QueuePositionTests(APITestCase):
    """What the page says instead of a spinner: how many runs stand before this one, whoever's
    they are, read from the status rows."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")
        cls.application = make_application(cls.user)
        cls.their_application = make_application(cls.other)

    def _run(self, application=None, *, provider="ollama", age_s=0, **fields):
        run = GenerationRun.objects.create(
            job_application=application or self.application, provider=provider, **fields
        )
        GenerationRun.objects.filter(pk=run.pk).update(
            created_at=timezone.now() - timedelta(seconds=age_s)
        )
        run.refresh_from_db()
        return run

    def test_counts_earlier_unfinished_runs_of_anyone_in_the_lane(self):
        self._run(self.their_application, age_s=30, status=GenerationRun.Status.running)
        self._run(self.their_application, age_s=20)
        self.assertEqual(runs_ahead(self._run(age_s=10)), 2)

    def test_finished_and_later_runs_dont_count(self):
        self._run(age_s=30, status=GenerationRun.Status.done)
        self._run(age_s=20, status=GenerationRun.Status.failed)
        mine = self._run(age_s=10)
        self._run(age_s=0)
        self.assertEqual(runs_ahead(mine), 0)

    def test_the_lanes_dont_wait_for_each_other(self):
        self._run(age_s=30, status=GenerationRun.Status.running)
        self.assertEqual(runs_ahead(self._run(provider="anthropic", age_s=10)), 0)
        self._run(provider="anthropic", age_s=20, status=GenerationRun.Status.running)
        # Both anthropic runs and not the ollama one: the commercial providers share a lane.
        self.assertEqual(runs_ahead(self._run(provider="openai", age_s=5)), 2)

    def test_a_running_run_stands_behind_nobody(self):
        self._run(age_s=30)
        mine = self._run(age_s=10, status=GenerationRun.Status.running)
        self.assertEqual(runs_ahead(mine), 0)

    def test_the_api_reports_it(self):
        self._run(self.their_application, age_s=30)
        mine = self._run(age_s=10)
        self.client.force_login(self.user)
        r = self.client.get(f"{RUNS_URL}{mine.pk}/")
        self.assertEqual(r.data["queue_ahead"], 1)


class QueueReportTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.application = make_application(make_user())

    def _failed(self, provider, error="boom"):
        GenerationRun.objects.create(
            job_application=self.application,
            provider=provider,
            status=GenerationRun.Status.failed,
            error=error,
        )

    def test_counts_failures_per_queue_and_leaves_out_user_cancels(self):
        cache.clear()
        self._failed("ollama")
        self._failed("ollama", GenerationRun.CANCELLED_ERROR)
        self._failed("anthropic")
        with patch("jac.queues.redis.from_url") as broker:
            broker.return_value.llen.return_value = 2
            report = queue_report()
        self.assertEqual(report["jac-ai"], {"waiting": 2, "failed": 1})
        self.assertEqual(report["jac-cloud"], {"waiting": 2, "failed": 1})
        self.assertEqual(report["jac-quick"], {"waiting": 2, "failed": 0})
        self.assertEqual(report["jac-mail"], {"waiting": 2, "failed": 0})

    def test_an_unreachable_broker_is_null_not_an_error(self):
        with (
            patch("jac.queues.redis.from_url", side_effect=redis.ConnectionError),
            self.assertLogs("jac.queues", level="WARNING"),
        ):
            report = queue_report()
        self.assertIsNone(report["jac-ai"]["waiting"])

    def test_the_endpoint_answers_over_plain_http_for_a_container_hostname(self):
        with (
            patch("jac.queues.redis.from_url") as broker,
            self.settings(SECURE_SSL_REDIRECT=True),
        ):
            broker.return_value.llen.return_value = 0
            r = self.client.get("/health/queues")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["jac-ai"]["waiting"], 0)


@override_settings(HIRSCHAI=TEST_HIRSCHAI)
class ApplicationAutoRunTests(APITestCase):
    """Creating an application auto-runs `standard` on the default executor —
    and ONLY creating (never retroactive, never on PATCH)."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()

    def setUp(self):
        self.client.force_login(self.user)

    def test_create_with_default_executor_enqueues_a_standard_run(self):
        executor = Executor("anthropic", "claude-sonnet-5", None)
        with (
            patch("jac.views.default_executor", return_value=executor),
            patch("jac.views.generate_run") as task,
        ):
            _mock_enqueue(task)
            r = self.client.post(
                APPS_URL,
                {"posting_text": "We need a Python engineer."},
                format="json",
            )
        self.assertEqual(r.status_code, 201, r.data)
        runs = GenerationRun.objects.filter(job_application_id=r.data["id"])
        self.assertEqual(runs.count(), 1)
        run = runs.get()
        self.assertEqual(run.mode, Mode.standard)
        self.assertEqual(run.provider, "anthropic")
        self.assertEqual(run.model, "claude-sonnet-5")
        self.assertEqual(run.task_id, "task-123")
        task.apply_async.assert_called_once()

    def test_a_default_key_without_a_model_list_fails_the_run_with_the_fix(self):
        """Never a silent switch to HirschAI: the run is there, failed, and says what to do.
        It never reached the queue, so it costs no budget."""
        row = LLMConfig(user=self.user, provider="anthropic", default=True)
        row.api_key = "sk-a"
        row.transfer_consent_at = timezone.now()
        row.save()
        left = generation_budget_left(self.user)
        with patch("jac.views.generate_run") as task:
            r = self.client.post(
                APPS_URL,
                {"posting_text": "We need a Python engineer."},
                format="json",
            )
        self.assertEqual(r.status_code, 201, r.data)
        run = GenerationRun.objects.get(job_application_id=r.data["id"])
        self.assertEqual(run.status, GenerationRun.Status.failed)
        self.assertEqual(run.provider, "anthropic")
        self.assertIn("press Check", run.error)
        task.apply_async.assert_not_called()
        self.assertEqual(generation_budget_left(self.user), left)

    def test_create_queues_a_hirschai_run_without_asking_the_model_server(self):
        """A model server that is asleep is normal, so a new application always gets its run:
        it waits in line and says so. The old gate silently dropped it."""
        with (
            patch("llm_connector.probe.request.urlopen") as urlopen,
            patch("jac.views.generate_run") as task,
        ):
            _mock_enqueue(task)
            r = self.client.post(
                APPS_URL,
                {"posting_text": "We need a Python engineer."},
                format="json",
            )
        self.assertEqual(r.status_code, 201)
        run = GenerationRun.objects.get(job_application_id=r.data["id"])
        self.assertEqual(run.provider, "ollama")
        urlopen.assert_not_called()

    def test_a_posting_over_the_cap_is_a_400_and_starts_nothing(self):
        with patch("jac.views.generate_run") as task:
            r = self.client.post(
                APPS_URL, {"posting_text": "x" * (MAX_POSTING_CHARS + 1)}, format="json"
            )
        self.assertEqual(r.status_code, 400)
        self.assertIn("posting_text", r.data)
        task.apply_async.assert_not_called()
        self.assertFalse(JobPosting.objects.exists())

    def test_a_posting_at_the_cap_is_fine(self):
        with patch("jac.views.generate_run") as task:
            _mock_enqueue(task)
            r = self.client.post(
                APPS_URL, {"posting_text": "x" * MAX_POSTING_CHARS}, format="json"
            )
        self.assertEqual(r.status_code, 201)

    def test_patch_never_auto_runs(self):
        application = make_application(self.user)
        with patch("jac.views.default_executor") as default:
            r = self.client.patch(
                f"{APPS_URL}{application.pk}/", {"notes": "hello"}, format="json"
            )
        self.assertEqual(r.status_code, 200)
        default.assert_not_called()
        self.assertEqual(application.runs.count(), 0)


class LetterChatViewTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        self.url = f"{APPS_URL}{self.application.pk}/chat/"

    def _chat(self, **body):
        payload = {
            "body": "Dear team, I am great.",
            "messages": [{"role": "user", "content": "make it warmer"}],
            **body,
        }
        return self.client.post(self.url, payload, format="json")

    def test_executor_error_is_a_400(self):
        from llm_connector.conf import ExecutorError

        with patch("jac.views.resolve_executor", side_effect=ExecutorError("no key")):
            r = self._chat(provider="anthropic")
        self.assertEqual(r.status_code, 400)

    def test_transcript_shape_is_still_guarded(self):
        with patch("jac.views.resolve_executor", return_value=Executor("ollama")):
            r = self._chat(messages=[])
        self.assertEqual(r.status_code, 400)

    def test_a_body_that_isnt_an_object_is_a_400(self):
        r = self.client.post(self.url, "[1, 2]", content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_a_letter_body_that_isnt_text_is_a_400(self):
        with patch("jac.views.resolve_executor", return_value=Executor("ollama")):
            r = self._chat(body=5)
        self.assertEqual(r.status_code, 400)
        self.assertIn("body", r.data)

    def test_a_provider_that_isnt_text_is_a_400(self):
        r = self._chat(provider=5)
        self.assertEqual(r.status_code, 400)
        self.assertIn("provider", r.data)


class ParagraphRewriteViewTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        self.url = f"{APPS_URL}{self.application.pk}/rewrite/"

    def test_rewrite_round_trip(self):
        """202 at once, then the worker does it, then the page reads the result."""
        with (
            patch("jac.views.resolve_executor", return_value=Executor("ollama")),
            queued_jobs() as task,
        ):
            r = self.client.post(self.url, {"text": "Old text."}, format="json")
        self.assertEqual(r.status_code, 202, r.data)
        task.apply_async.assert_called_once()
        with (
            patch("jac.ai_jobs.resolve_executor", return_value=Executor("ollama")),
            patch("jac.ai_jobs.ParagraphRewrite") as rewrite_cls,
        ):
            rewrite_cls.return_value.rewrite.return_value = "New text."
            run_ai_job(str(r.data["id"]))
        job = self.client.get(f"/api/llm/jobs/{r.data['id']}/").data
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["result"], {"text": "New text."})

    def test_a_model_that_returns_nothing_fails_the_job(self):
        with queued_jobs():
            r = self.client.post(self.url, {"text": "Old text."}, format="json")
        with (
            patch("jac.ai_jobs.resolve_executor", return_value=Executor("ollama")),
            patch("jac.ai_jobs.ParagraphRewrite") as rewrite_cls,
        ):
            rewrite_cls.return_value.rewrite.return_value = ""
            run_ai_job(str(r.data["id"]))
        job = AiJob.objects.get(pk=r.data["id"])
        self.assertEqual(job.status, AiJob.Status.failed)
        self.assertIn("nothing", job.error)

    def test_blank_text_is_a_400(self):
        r = self.client.post(self.url, {"text": "   "}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_the_letters_language_and_form_reach_the_prompt(self):
        """[fullstack]-letter-register-de: a "more formal" rewrite of an ihr letter must
        not bring "Sie" back, so the editor sends the letter's form along. The LETTER's
        language, like /shorten/: the user can switch the letter after the run."""
        with queued_jobs():
            r = self.client.post(
                self.url,
                {"text": "Alt.", "language": "de", "address_form": "ihr"},
                format="json",
            )
        self.assertEqual(r.status_code, 202, r.data)
        with (
            patch("jac.ai_jobs.resolve_executor", return_value=Executor("ollama")),
            patch("jac.ai_jobs.ParagraphRewrite") as rewrite_cls,
        ):
            rewrite_cls.return_value.rewrite.return_value = "Neu."
            run_ai_job(str(r.data["id"]))
        kwargs = rewrite_cls.call_args.kwargs
        self.assertEqual(kwargs["language"], "de")
        self.assertEqual(kwargs["address_form"], "ihr")

    def test_the_users_writing_rules_reach_the_prompt(self):
        """Read when the job runs, not when it was queued: the rules as they stand."""
        with queued_jobs():
            r = self.client.post(self.url, {"text": "Alt."}, format="json")
        self.user.personality.style_rules = "No exclamation marks."
        self.user.personality.save()
        with (
            patch("jac.ai_jobs.resolve_executor", return_value=Executor("ollama")),
            patch("jac.ai_jobs.ParagraphRewrite") as rewrite_cls,
        ):
            rewrite_cls.return_value.rewrite.return_value = "Neu."
            run_ai_job(str(r.data["id"]))
        self.assertEqual(
            rewrite_cls.call_args.kwargs["style_rules"], ["No exclamation marks."]
        )

    def test_an_unknown_form_is_a_400(self):
        # It lands in a prompt: validated, never passed through.
        with patch("jac.views.resolve_executor", return_value=Executor("ollama")):
            r = self.client.post(
                self.url, {"text": "Alt.", "address_form": "Sie"}, format="json"
            )
        self.assertEqual(r.status_code, 400)
        self.assertIn("address_form", r.data)

    def test_a_body_that_isnt_an_object_is_a_400(self):
        for body in ("[1, 2]", '"Old text."', "5", "null"):
            r = self.client.post(self.url, body, content_type="application/json")
            self.assertEqual(r.status_code, 400, body)

    def test_values_that_arent_text_are_a_400(self):
        for field, body in (
            ("text", {"text": 5}),
            ("instruction", {"text": "Alt.", "instruction": 5}),
            ("language", {"text": "Alt.", "language": ["de"]}),
            ("provider", {"text": "Alt.", "provider": 5}),
            ("model", {"text": "Alt.", "model": {"a": 1}}),
        ):
            r = self.client.post(self.url, body, format="json")
            self.assertEqual(r.status_code, 400, body)
            self.assertIn(field, r.data)

    def test_the_passage_and_the_instruction_are_capped(self):
        r = self.client.post(
            self.url, {"text": "x" * (ParagraphRewrite._MAX_CHARS + 1)}, format="json"
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("Passage too long", str(r.data["text"]))
        r = self.client.post(
            self.url, {"text": "Alt.", "instruction": "x" * 501}, format="json"
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("instruction", r.data)
        with queued_jobs():
            r = self.client.post(
                self.url, {"text": "Alt.", "instruction": "x" * 500}, format="json"
            )
        self.assertEqual(r.status_code, 202, r.data)


class PinnedEntriesApiTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")
        cls.application = make_application(cls.user)
        cls.skill = Skill.objects.create(user=cls.user, name="Python")
        cls.foreign_skill = Skill.objects.create(user=cls.other, name="Theirs")

    def setUp(self):
        self.client.force_login(self.user)
        self.url = f"{APPS_URL}{self.application.pk}/"

    def _patch_pins(self, pins):
        return self.client.patch(self.url, {"pinned_entries": pins}, format="json")

    def test_patch_round_trip_dedupes(self):
        pin = f"skill:{self.skill.pk}"
        r = self._patch_pins([pin, pin])
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["pinned_entries"], [pin])

    def test_malformed_ids_are_rejected(self):
        self.assertEqual(self._patch_pins(["skill:abc"]).status_code, 400)
        self.assertEqual(self._patch_pins(["drone:1"]).status_code, 400)
        self.assertEqual(self._patch_pins("skill:1").status_code, 400)  # not a list

    def test_foreign_entries_are_rejected(self):
        r = self._patch_pins([f"skill:{self.foreign_skill.pk}"])
        self.assertEqual(r.status_code, 400)

    def test_the_pin_cap_is_enforced(self):
        pins = [f"skill:{self.skill.pk}"] * 51
        self.assertEqual(self._patch_pins(pins).status_code, 400)


class ApplicationFitApiTests(APITestCase):
    """`fit`: how well the user fits the posting, 1 to 5, or not rated (null)."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        self.url = f"{APPS_URL}{self.application.pk}/"

    def _patch(self, fit):
        return self.client.patch(self.url, {"fit": fit}, format="json")

    def test_not_rated_until_someone_rates_it(self):
        self.assertIsNone(self.client.get(self.url).data["fit"])

    def test_one_to_five_saves(self):
        for fit in (1, 5, 3):
            with self.subTest(fit=fit):
                r = self._patch(fit)
                self.assertEqual(r.status_code, 200, r.data)
                self.assertEqual(r.data["fit"], fit)
        self.application.refresh_from_db()
        self.assertEqual(self.application.fit, 3)

    def test_outside_the_scale_is_refused(self):
        for fit in (0, 6, -1, "lots"):
            with self.subTest(fit=fit):
                self.assertEqual(self._patch(fit).status_code, 400)

    def test_null_clears_it(self):
        self._patch(4)
        r = self._patch(None)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIsNone(r.data["fit"])


class ApplicationApplyDetailsApiTests(APITestCase):
    """Where the application goes (`apply_url`, `apply_note`) and the email to send it with
    (`email_body`): optional, editable on the application page, filled by Claude or the user."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        self.url = f"{APPS_URL}{self.application.pk}/"

    def _patch(self, **body):
        return self.client.patch(self.url, body, format="json")

    def test_empty_until_someone_fills_them(self):
        row = self.client.get(self.url).data
        self.assertEqual(row["apply_url"], "")
        self.assertEqual(row["apply_note"], "")
        self.assertEqual(row["email_body"], "")
        self.assertEqual(row["salary_note"], "")

    def test_they_save_and_read_back(self):
        body = {
            "apply_url": "https://jobs.example.com/apply/4711?src=jac",
            "apply_note": "Reference DE-4711. Only through the portal, one PDF.",
            "email_body": "Sehr geehrte Frau Muster,\n\nanbei meine Bewerbung.\n\nGrüße",
            "salary_note": "Ask 72k. TV-L E13 Stufe 3 is about 62k; the market 65 to 80k.",
        }
        r = self._patch(**body)
        self.assertEqual(r.status_code, 200, r.data)
        self.application.refresh_from_db()
        for field, value in body.items():
            with self.subTest(field=field):
                self.assertEqual(r.data[field], value)
                self.assertEqual(getattr(self.application, field), value)

    def test_a_long_portal_link_fits(self):
        url = "https://jobs.example.com/apply?" + "x" * 400
        r = self._patch(apply_url=url)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["apply_url"], url)

    def test_what_isnt_a_link_or_is_too_long_is_refused(self):
        for url in ("not a link", "https://jobs.example.com/?" + "x" * 600):
            with self.subTest(url=url[:30]):
                self.assertEqual(self._patch(apply_url=url).status_code, 400)

    def test_an_endless_note_or_email_is_refused(self):
        self.assertEqual(self._patch(apply_note="x" * 20_001).status_code, 400)
        self.assertEqual(self._patch(email_body="x" * 20_001).status_code, 400)
        self.assertEqual(self._patch(salary_note="x" * 20_001).status_code, 400)

    def test_blank_clears_them(self):
        self._patch(apply_url="https://jobs.example.com/", email_body="Hallo")
        r = self._patch(apply_url="", email_body="")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["apply_url"], "")
        self.assertEqual(r.data["email_body"], "")


class PortfolioLinkChoiceApiTests(APITestCase):
    """Whether an application's exports carry the portfolio link + QR: its own choice
    (`include_portfolio_link`), else the owner's `portfolio_link_by_default`, which is off.
    jac is public, and someone trying it doesn't want their CV pointing at this site."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        self.url = f"{APPS_URL}{self.application.pk}/"

    def _by_default(self, on):
        self.user.profile.portfolio_link_by_default = on
        self.user.profile.save(update_fields=["portfolio_link_by_default"])

    def _row(self):
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        return r.data

    def test_off_unless_someone_says_otherwise(self):
        row = self._row()
        self.assertIsNone(row["include_portfolio_link"])
        self.assertFalse(row["portfolio_link_on"])

    def test_the_default_turns_it_on_for_every_application_that_hasnt_chosen(self):
        later = make_application(self.user)
        self._by_default(True)
        self.assertTrue(self._row()["portfolio_link_on"])
        rows = self.client.get(APPS_URL).data["results"]
        self.assertEqual(
            {r["id"]: r["portfolio_link_on"] for r in rows},
            {self.application.pk: True, later.pk: True},
        )

    def test_an_application_turns_it_off_against_the_default(self):
        self._by_default(True)
        r = self.client.patch(
            self.url, {"include_portfolio_link": False}, format="json"
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(r.data["include_portfolio_link"])
        self.assertFalse(r.data["portfolio_link_on"])

    def test_an_application_turns_it_on_without_the_default(self):
        r = self.client.patch(self.url, {"include_portfolio_link": True}, format="json")
        self.assertTrue(r.data["portfolio_link_on"])

    def test_null_follows_the_default_again(self):
        self._by_default(True)
        self.client.patch(self.url, {"include_portfolio_link": False}, format="json")
        r = self.client.patch(self.url, {"include_portfolio_link": None}, format="json")
        self.assertIsNone(r.data["include_portfolio_link"])
        self.assertTrue(r.data["portfolio_link_on"])

    def test_the_list_reads_the_default_with_the_rows_not_once_per_row(self):
        from django.test.utils import CaptureQueriesContext

        def queries():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client.get(APPS_URL).status_code, 200)
            return len(ctx)

        one = queries()
        for _ in range(3):
            make_application(self.user)
        self.assertEqual(queries(), one)


@override_settings(HIRSCHAI=TEST_HIRSCHAI)
class GenerationRunParamsTests(APITestCase):
    """[fullstack]-model-knobs: per-run effort (`params`), validated against the run's
    model's knob spec in the key's stored list; HirschAI has no knobs."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        row = LLMConfig(user=self.user, provider="anthropic", models=ANTHROPIC_MODELS)
        row.api_key = "sk-a"
        row.transfer_consent_at = timezone.now()
        row.save()

    def _post(self, **body):
        payload = {"job_application": self.application.pk, **body}
        with patch("jac.views.generate_run") as task:
            _mock_enqueue(task)
            return self.client.post(RUNS_URL, payload, format="json")

    def test_valid_params_persist_and_echo(self):
        r = self._post(provider="anthropic", mode="high", params={"effort": "high"})
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["params"], {"effort": "high"})
        run = GenerationRun.objects.get(pk=r.data["id"])
        self.assertEqual(run.params, {"effort": "high"})

    def test_temperature_is_no_knob_anymore(self):
        # A 400 on every current Claude model: offered by none, refused here.
        r = self._post(provider="anthropic", params={"temperature": 0.3})
        self.assertEqual(r.status_code, 400)
        self.assertIn("params", r.data)

    def test_unknown_knob_is_rejected(self):
        r = self._post(provider="anthropic", params={"top_k": 5})
        self.assertEqual(r.status_code, 400)

    def test_the_levels_are_the_picked_models_own(self):
        haiku = "claude-haiku-4-5-20251001"  # a token budget: low/medium/high only
        r = self._post(provider="anthropic", model=haiku, params={"effort": "max"})
        self.assertEqual(r.status_code, 400)
        r = self._post(provider="anthropic", model=haiku, params={"effort": "high"})
        self.assertEqual(r.status_code, 201, r.data)
        r = self._post(
            provider="anthropic", model="claude-opus-4-8", params={"effort": "max"}
        )
        self.assertEqual(r.status_code, 201, r.data)

    def test_knobs_on_hirschai_are_rejected(self):
        r = self._post(provider="ollama", params={"effort": "high"})
        self.assertEqual(r.status_code, 400)


class LetterChatStreamTests(APITestCase):
    """[fullstack]-chat-assistant-rework: the chat action becomes an SSE stream
    (`text/event-stream`, `data: {"delta"|"done"|"error"}` lines) behind an
    `llm-chat` scoped throttle. At unskip time DELETE the JSON-era tests in
    LetterChatViewTests (test_any_executor_chats +
    test_chat_round_trip_without_patching_letterchat); the 400 guards there stay."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        self.url = f"{APPS_URL}{self.application.pk}/chat/"
        cache.clear()  # scoped-throttle history lives in the default cache

    def _chat(self, **body):
        payload = {
            "body": "Dear team.",
            "messages": [{"role": "user", "content": "hi"}],
            **body,
        }
        return self.client.post(self.url, payload, format="json")

    def test_chat_streams_sse_deltas_and_done(self):
        with (
            patch(
                "jac.views.resolve_executor",
                return_value=Executor("fake", "fake-1", self.user),
            ),
            patch.object(LetterChat, "stream", return_value=iter(["Hel", "lo"])),
        ):
            r = self._chat()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "text/event-stream")
        self.assertEqual(r["X-Accel-Buffering"], "no")
        body = _stream_body(r)
        events = [
            json.loads(line[len("data:") :])
            for line in body.splitlines()
            if line.startswith("data:")
        ]
        self.assertEqual(events, [{"delta": "Hel"}, {"delta": "lo"}, {"done": True}])

    def test_shape_problems_400_as_json_before_any_stream(self):
        with patch(
            "jac.views.resolve_executor",
            return_value=Executor("fake", "fake-1", self.user),
        ):
            r = self._chat(messages=[])
        self.assertEqual(r.status_code, 400)
        self.assertIn("messages", r.data)

    def test_the_letters_language_and_form_reach_the_assistant(self):
        """[fullstack]-letter-register-de: a REVISED BODY drafted in the wrong "you" would
        undo the letter's register in one click."""
        with (
            patch(
                "jac.views.resolve_executor",
                return_value=Executor("fake", "fake-1", self.user),
            ),
            patch("jac.views.LetterChat") as chat_cls,
        ):
            chat_cls._MAX_TRANSCRIPT_CHARS = LetterChat._MAX_TRANSCRIPT_CHARS
            chat_cls._MAX_BODY_CHARS = LetterChat._MAX_BODY_CHARS
            chat_cls.return_value.stream.return_value = iter(["ok"])
            r = self._chat(language="de", address_form="ihr")
            _stream_body(r)
        self.assertEqual(r.status_code, 200)
        kwargs = chat_cls.call_args.kwargs
        self.assertEqual(kwargs["language"], "de")
        self.assertEqual(kwargs["address_form"], "ihr")
        # A drafted REVISED BODY follows the user's rules like the first draft did.
        self.assertEqual(
            kwargs["style_rules"],
            style_rules(PersonalityProfile.objects.get(user=self.user)),
        )

    def test_an_unknown_form_is_a_400(self):
        with patch(
            "jac.views.resolve_executor",
            return_value=Executor("fake", "fake-1", self.user),
        ):
            r = self._chat(address_form="euch")
        self.assertEqual(r.status_code, 400)
        self.assertIn("address_form", r.data)

    @override_settings(REST_FRAMEWORK=THROTTLED_RF)
    def test_chat_is_rate_limited(self):
        # Throttling runs before validation, so cheap shape-400s count turns.
        with patch(
            "jac.views.resolve_executor",
            return_value=Executor("fake", "fake-1", self.user),
        ):
            self.assertEqual(self._chat(messages=[]).status_code, 400)
            self.assertEqual(self._chat(messages=[]).status_code, 400)
            self.assertEqual(self._chat(messages=[]).status_code, 429)


def _reply_that_breaks_off():
    yield "Hel"
    raise RuntimeError("the model server went away")


class LetterChatLimitTests(APITestCase):
    """The pace alone allowed about 40 replies side by side per account, each holding a web thread
    for up to two minutes, and there was no daily budget at all."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        self.url = f"{APPS_URL}{self.application.pk}/chat/"
        cache.clear()  # the lock and the throttle history live in the default cache
        self.addCleanup(cache.clear)
        executor = patch(
            "jac.views.resolve_executor",
            return_value=Executor("fake", "fake-1", self.user),
        )
        executor.start()
        self.addCleanup(executor.stop)
        stream = patch.object(
            LetterChat, "stream", side_effect=lambda: iter(["Hel", "lo"])
        )
        self.stream = stream.start()
        self.addCleanup(stream.stop)

    def _chat(self, **body):
        payload = {"messages": [{"role": "user", "content": "hi"}], **body}
        return self.client.post(self.url, payload, format="json")

    def test_a_second_reply_waits_for_the_first(self):
        first = self._chat()
        self.assertEqual(first.status_code, 200)
        second = self._chat()
        self.assertEqual(second.status_code, 429)
        self.assertIn("messages", second.data)  # what the chat panel shows
        _stream_body(first)
        self.assertEqual(self._chat().status_code, 200)

    def test_another_account_isnt_held_up(self):
        self.assertEqual(self._chat().status_code, 200)
        other = make_user("bob")
        self.client.force_login(other)
        url = f"{APPS_URL}{make_application(other).pk}/chat/"
        r = self.client.post(
            url, {"messages": [{"role": "user", "content": "hi"}]}, format="json"
        )
        self.assertEqual(r.status_code, 200)

    def test_a_reply_that_breaks_off_frees_the_lock(self):
        self.stream.side_effect = _reply_that_breaks_off
        with self.assertLogs("jac.views", level="ERROR"):
            body = _stream_body(self._chat())
        self.assertIn('"error"', body)
        self.assertEqual(self._chat().status_code, 200)

    def test_a_client_that_leaves_mid_reply_frees_the_lock(self):
        """What a disconnect does: the async generator closes, and with it the sync one."""
        streams = []
        serve = jac_views._serve_chunk_by_chunk

        def keep(events):
            streams.append(serve(events))
            return streams[-1]

        async def read_one_chunk_and_leave(stream):
            await anext(stream)
            await stream.aclose()

        with patch("jac.views._serve_chunk_by_chunk", side_effect=keep):
            self.assertEqual(self._chat().status_code, 200)
            self.assertEqual(self._chat().status_code, 429)
            async_to_sync(read_one_chunk_and_leave)(streams[0])
            self.assertEqual(self._chat().status_code, 200)

    def test_a_stream_nobody_reads_holds_the_lock_no_longer_than_a_reply_may_take(self):
        with patch("jac.views.cache") as lock:
            lock.add.return_value = True
            self.assertEqual(self._chat().status_code, 200)
        self.assertEqual(
            lock.add.call_args.args[2],
            jac_views.JobApplicationViewSet.CHAT_WALL_CLOCK_S,
        )

    def test_a_refused_request_takes_no_lock(self):
        self.assertEqual(self._chat(messages=[]).status_code, 400)
        self.assertEqual(self._chat().status_code, 200)

    @override_settings(REST_FRAMEWORK=CHAT_ONCE_A_DAY)
    def test_the_daily_budget_runs_out(self):
        _stream_body(self._chat())
        r = self._chat()
        self.assertEqual(r.status_code, 429)
        self.assertNotIn("messages", r.data)  # the throttle's answer, not the lock's


# --- [fullstack]-education-degree ---------------------------------------------------
# ACTIVE guide (activated 2026-08-07, rescoped to `degree_level` alone). Red until the
# serializer exposes the field.


class EducationDegreeApiTests(APITestCase):
    """The new field has to reach the SPA form — the user classifies their own education;
    nothing infers a degree level from free text or from the grade field."""

    EDU_URL = "/api/jac/education/"

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()

    def setUp(self):
        self.client.force_login(self.user)

    def _create(self, **kw):
        return self.client.post(
            self.EDU_URL,
            {
                "institution": "FU Berlin",
                "field_of_study": "Physics",
                "started": "2012-10-01",
                **kw,
            },
            format="json",
        )

    def test_the_default_comes_back_on_create(self):
        """Omitting it claims nothing — an unclassified row is not a degree."""
        r = self._create()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["degree_level"], 0)

    def test_the_level_round_trips(self):
        r = self._create(degree_level=3)  # bachelor
        self.assertEqual(r.status_code, 201, r.data)
        pk = r.data["id"]
        patched = self.client.patch(
            f"{self.EDU_URL}{pk}/", {"degree_level": 4}, format="json"
        )
        self.assertEqual(patched.status_code, 200, patched.data)
        self.assertEqual(patched.data["degree_level"], 4)

    def test_an_out_of_range_level_is_rejected(self):
        r = self._create(degree_level=9)
        self.assertEqual(r.status_code, 400)
        self.assertIn("degree_level", r.data)

    def test_a_grade_alone_does_not_make_a_degree(self):
        """The rejected alternative, pinned so it can't creep back: `grade` is display
        data. Leaving it off a CV must not change what the entry IS."""
        r = self._create(grade="2.6")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["degree_level"], 0)


# --- [fullstack]-cv-section-toggles -------------------------------------------------


class SkillYearsApiTests(APITestCase):
    """The skills page reads the years from the list and sorts by them on the server: the
    years are counted in Python, so that sort is too, before the page is cut."""

    URL = "/api/jac/skills/"

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        job = Job.objects.create(
            user=cls.user,
            title="Dev",
            company="Acme",
            started="2015-01-01",
            ended="2020-06-30",
        )
        cls.cpp = Skill.objects.create(user=cls.user, name="C++")
        job.skills.add(cls.cpp)
        cls.drums = Skill.objects.create(
            user=cls.user, name="Drums", years_of_experience_override=1
        )
        cls.piano = Skill.objects.create(
            user=cls.user, name="Piano", first_used="1994-08-01", favourite=True
        )
        cls.kotlin = Skill.objects.create(user=cls.user, name="Kotlin")

    def setUp(self):
        self.client.force_login(self.user)

    def _names(self, ordering):
        with patch("django.utils.timezone.localdate", return_value=date(2026, 11, 21)):
            r = self.client.get(self.URL, {"ordering": ordering})
        self.assertEqual(r.status_code, 200, r.data)
        return [row["name"] for row in r.data["results"]]

    def test_the_list_counts_the_end_date(self):
        with patch("django.utils.timezone.localdate", return_value=date(2026, 11, 21)):
            rows = self.client.get(self.URL).data["results"]
        years = {row["name"]: row["years_of_experience"] for row in rows}
        self.assertEqual(years, {"C++": 5, "Drums": 1, "Piano": 32, "Kotlin": None})

    def test_most_years_first_and_nothing_counted_last(self):
        self.assertEqual(
            self._names("-years_of_experience"), ["Piano", "C++", "Drums", "Kotlin"]
        )
        self.assertEqual(
            self._names("years_of_experience"), ["Kotlin", "Drums", "C++", "Piano"]
        )

    def test_favourites_first_then_years(self):
        self.assertEqual(
            self._names("-favourite,years_of_experience"),
            ["Piano", "Kotlin", "Drums", "C++"],
        )

    def test_the_page_is_cut_after_the_sort(self):
        with (
            patch("django.utils.timezone.localdate", return_value=date(2026, 11, 21)),
            patch("rest_framework.pagination.PageNumberPagination.page_size", 2),
        ):
            r = self.client.get(self.URL, {"ordering": "-years_of_experience"})
        self.assertEqual([row["name"] for row in r.data["results"]], ["Piano", "C++"])
        self.assertEqual(r.data["count"], 4)


class SkillCertificationLinkApiTests(APITestCase):
    """One link between a skill and a certification: the certification's `skills`, which the
    skill editor writes from its side as `certifications`."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")
        cls.shell = Skill.objects.create(user=cls.user, name="Shell")
        cls.cert = Certification.objects.create(
            user=cls.user, name="Shell Scripting", issuer="Udemy"
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_the_skill_page_and_the_certification_page_show_the_same_link(self):
        r = self.client.patch(
            f"/api/jac/skills/{self.shell.pk}/",
            {"certifications": [self.cert.pk]},
            format="json",
        )
        self.assertEqual(r.data["certifications"], [self.cert.pk])
        cert = self.client.get(f"/api/jac/certifications/{self.cert.pk}/").data
        self.assertEqual(cert["skills"], [self.shell.pk])
        self.client.patch(
            f"/api/jac/certifications/{self.cert.pk}/", {"skills": []}, format="json"
        )
        skill = self.client.get(f"/api/jac/skills/{self.shell.pk}/").data
        self.assertEqual(skill["certifications"], [])

    def test_a_new_skill_takes_its_certifications(self):
        r = self.client.post(
            "/api/jac/skills/",
            {"name": "Bash", "certifications": [self.cert.pk]},
            format="json",
        )
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIn(r.data["id"], self.cert.skills.values_list("pk", flat=True))

    def test_someone_elses_certification_is_refused(self):
        theirs = Certification.objects.create(user=self.other, name="X", issuer="Y")
        r = self.client.patch(
            f"/api/jac/skills/{self.shell.pk}/",
            {"certifications": [theirs.pk]},
            format="json",
        )
        self.assertEqual(r.status_code, 400)
        self.assertFalse(theirs.skills.exists())


class SectionsOffApiTests(APITestCase):
    """Whole sections switched off for one application. Unknown keys are a 400, not a
    silent no-op: a typo that quietly does nothing is the worst failure mode here."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        self.url = f"{APPS_URL}{self.application.pk}/"

    def _patch(self, sections):
        return self.client.patch(self.url, {"sections_off": sections}, format="json")

    def test_defaults_to_every_section_on(self):
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["sections_off"], [])

    def test_round_trips_and_dedupes(self):
        r = self._patch(["certifications", "languages", "certifications"])
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["sections_off"], ["certifications", "languages"])

    def test_unknown_sections_are_rejected(self):
        # "certification" (singular) is the plausible typo — cv_content uses the plural.
        self.assertEqual(self._patch(["certification"]).status_code, 400)
        self.assertEqual(self._patch(["hobbies"]).status_code, 400)

    def test_a_bare_string_is_not_a_list(self):
        self.assertEqual(self._patch("certifications").status_code, 400)

    def test_can_be_cleared_again(self):
        self._patch(["certifications"])
        r = self._patch([])
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["sections_off"], [])


# --- [fullstack]-letter-fit ---------------------------------------------------------


class ShortenLetterViewTests(APITestCase):
    """The page fit is measured in the BROWSER (react-pdf); the server only does the
    language part, so the word budget arrives from the client."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")
        cls.application = make_application(cls.user)

    def setUp(self):
        self.client.force_login(self.user)
        self.url = f"{APPS_URL}{self.application.pk}/shorten/"

    def _post(self, **body):
        return self.client.post(
            self.url,
            {"body": "One.\n\nTwo.", "target_words": 120, **body},
            format="json",
        )

    def _run(self, job_id, shortened):
        with (
            patch("jac.ai_jobs.resolve_executor", return_value=Executor("ollama")),
            patch("jac.ai_jobs.ShortenLetter") as cls,
        ):
            cls.return_value.shorten.return_value = shortened
            run_ai_job(str(job_id))
        return cls

    def test_round_trip(self):
        with queued_jobs():
            r = self._post()
        self.assertEqual(r.status_code, 202, r.data)
        self._run(r.data["id"], "Tighter.\n\nStill two.")
        job = self.client.get(f"/api/llm/jobs/{r.data['id']}/").data
        self.assertEqual(job["result"], {"body": "Tighter.\n\nStill two."})

    def test_the_users_writing_rules_reach_the_prompt(self):
        with queued_jobs():
            r = self._post()
        cls = self._run(r.data["id"], "Tighter.\n\nStill two.")
        self.assertEqual(
            cls.call_args.kwargs["style_rules"],
            style_rules(PersonalityProfile.objects.get(user=self.user)),
        )

    def test_the_budget_is_required_and_sane(self):
        self.assertEqual(
            self.client.post(self.url, {"body": "x"}, format="json").status_code, 400
        )
        self.assertEqual(self._post(target_words=2).status_code, 400)
        self.assertEqual(self._post(target_words=100000).status_code, 400)

    def test_another_users_application_is_not_reachable(self):
        self.client.force_login(self.other)
        self.assertIn(self._post().status_code, (403, 404))

    def test_the_letters_form_reaches_the_prompt(self):
        with queued_jobs():
            r = self._post(language="de", address_form="sie")
        self.assertEqual(r.status_code, 202, r.data)
        cls = self._run(r.data["id"], "Kürzer.\n\nImmer noch zwei.")
        self.assertEqual(cls.call_args.kwargs["address_form"], "sie")

    def test_an_unknown_form_is_a_400(self):
        r = self._post(address_form="dich")
        self.assertEqual(r.status_code, 400)
        self.assertIn("address_form", r.data)

    def test_a_body_that_isnt_text_is_a_400(self):
        r = self._post(body=5)
        self.assertEqual(r.status_code, 400)
        self.assertIn("body", r.data)


SAMPLE_URL = "/api/jac/sample-career/"
# The throttle test's REST_FRAMEWORK: the live dict + a tiny sample-career rate.
THROTTLED_SAMPLE_RF = {
    **dj_settings.REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {"sample-career": "1/min"},
}


class SampleCareerApiTests(APITestCase):
    """POST /sample-career/ fills an empty career DB and refuses everything else."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")

    def setUp(self):
        self.client.force_login(self.user)
        cache.clear()  # scoped-throttle history lives in the default cache

    def _post(self):
        return self.client.post(SAMPLE_URL)

    def _counts(self, user):
        return {
            model.__name__: model.objects.filter(user=user).count()
            for model in ENTRY_MODELS
        }

    def test_anonymous_is_refused(self):
        self.client.logout()
        self.assertIn(self._post().status_code, (401, 403))
        self.assertFalse(any(self._counts(self.user).values()))

    def test_loads_the_small_career_for_the_requesting_user_only(self):
        r = self._post()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(
            self._counts(self.user),
            {
                "Education": 1,
                "Certification": 0,
                "Skill": 8,
                "Job": 2,
                "Project": 1,
                "Language": 2,
            },
        )
        self.assertEqual(r.data["created"]["jobs"], 2)
        self.assertFalse(any(self._counts(self.other).values()))

    def test_the_entries_say_they_are_sample_data(self):
        self._post()
        for name in (
            *Job.objects.filter(user=self.user).values_list("company", flat=True),
            *Project.objects.filter(user=self.user).values_list("name", flat=True),
            *Education.objects.filter(user=self.user).values_list(
                "institution", flat=True
            ),
        ):
            self.assertIn("(sample)", name)

    def test_the_references_resolve(self):
        self._post()
        project = Project.objects.get(user=self.user)
        self.assertEqual(project.job.title, "Data Analyst")
        self.assertEqual(project.skills.count(), 2)
        self.assertTrue(
            Skill.objects.get(user=self.user, name="Django").builds_on.exists()
        )
        self.assertEqual(Location.objects.filter(user=self.user).count(), 1)

    def test_any_career_entry_makes_it_a_409_and_writes_nothing(self):
        Language.objects.create(user=self.user, name="French")
        r = self._post()
        self.assertEqual(r.status_code, 409)
        self.assertIn("detail", r.data)
        counts = self._counts(self.user)
        self.assertEqual(counts["Language"], 1)
        self.assertEqual(sum(counts.values()), 1)

    def test_a_second_post_is_a_409_and_doubles_nothing(self):
        self.assertEqual(self._post().status_code, 201)
        before = self._counts(self.user)
        self.assertEqual(self._post().status_code, 409)
        self.assertEqual(self._counts(self.user), before)

    def test_a_refusal_inside_the_transaction_still_writes_nothing(self):
        """The double click: both requests pass the first check, the second one loses at the
        check inside the transaction."""
        with patch("jac.career_import.has_career_entries", side_effect=[False, True]):
            self.assertEqual(self._post().status_code, 409)
        self.assertFalse(any(self._counts(self.user).values()))

    def test_it_loads_again_after_the_career_was_emptied(self):
        self._post()
        wipe_career(self.user)
        self.assertEqual(self._post().status_code, 201)
        self.assertEqual(Location.objects.filter(user=self.user).count(), 1)

    def test_system_default_domains_are_reused(self):
        system, _ = User.objects.get_or_create(
            username=dj_settings.SYSTEM_USER_USERNAME, defaults={"is_active": False}
        )
        shared = Domain.objects.create(user=system, name="logistics")
        self._post()
        self.assertFalse(
            Domain.objects.filter(user=self.user, name="logistics").exists()
        )
        self.assertIn(shared, Job.objects.get(title="Data Analyst").domains.all())

    def test_it_queues_no_run_and_calls_no_model(self):
        with (
            patch("jac.views.generate_run") as task,
            patch("jac.llm_prompts.complete") as model,
        ):
            self.assertEqual(self._post().status_code, 201)
        task.apply_async.assert_not_called()
        model.assert_not_called()
        self.assertFalse(GenerationRun.objects.exists())

    @override_settings(REST_FRAMEWORK=THROTTLED_SAMPLE_RF)
    def test_it_is_throttled(self):
        self.assertEqual(self._post().status_code, 201)
        self.assertEqual(self._post().status_code, 429)


EXPORT_URL = "/api/jac/career/export/"


class CareerExportApiTests(APITestCase):
    """GET /career/export/ is the `cv_export` file: what `cv_import` reads, for the user only."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")

    def setUp(self):
        self.client.force_login(self.user)

    def _export(self):
        r = self.client.get(EXPORT_URL)
        self.assertEqual(r.status_code, 200)
        return json.loads(r.content)  # the bytes the browser gets, dates as strings

    def test_anonymous_is_refused(self):
        self.client.logout()
        self.assertIn(self.client.get(EXPORT_URL).status_code, (401, 403))

    def test_the_file_imports_back_as_the_same_career(self):
        load_sample_career(self.user)
        data = self._export()
        self.assertEqual(len(data["jobs"]), 2)
        self.assertEqual(data["jobs"][0]["started"][:4], "2018")  # ISO, oldest first
        import_career(self.other, data)
        self.client.force_login(self.other)
        self.assertEqual(self._export(), data)

    def test_only_the_users_own_rows(self):
        Job.objects.create(
            user=self.other, title="Theirs", company="Bob AG", started="2020-01-01"
        )
        data = self._export()
        self.assertEqual(data["jobs"], [])
        self.assertEqual(
            sorted(data),
            [
                "certifications",
                "domains",
                "educations",
                "jobs",
                "languages",
                "locations",
                "projects",
                "skills",
            ],
        )


CAREER_IMPORT_URL = "/api/jac/career/import/"
THROTTLED_IMPORT_RF = {
    **dj_settings.REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {"career-import": "1/min", "application-import": "1/min"},
}


def _upload(client, url, data, name="file.json"):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    return client.post(
        url,
        {"file": SimpleUploadedFile(name, body, content_type="application/json")},
        format="multipart",
    )


class CareerImportApiTests(APITestCase):
    """POST /career/import/ fills an EMPTY career from the download, every row checked as the
    editor checks it; a file it can't take is a 400 that writes nothing, never a 500."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")

    def setUp(self):
        self.client.force_login(self.user)
        cache.clear()  # scoped-throttle history lives in the default cache

    def _counts(self, user):
        return sum(m.objects.filter(user=user).count() for m in ENTRY_MODELS)

    def _job(self, **kw):
        return {
            "jobs": [{"title": "Dev", "company": "Acme", "started": "2020-01-01", **kw}]
        }

    def test_anonymous_is_refused(self):
        self.client.logout()
        r = _upload(self.client, CAREER_IMPORT_URL, self._job())
        self.assertIn(r.status_code, (401, 403))

    def test_the_download_round_trips_favourites_included(self):
        load_sample_career(self.other)
        job = Job.objects.filter(user=self.other).order_by("started").first()
        job.favourite = True
        job.save()
        self.client.force_login(self.other)
        data = json.loads(self.client.get(EXPORT_URL).content)
        self.client.force_login(self.user)
        r = _upload(self.client, CAREER_IMPORT_URL, data)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["created"]["jobs"], 2)
        self.assertEqual(r.data["warnings"], [])
        self.assertEqual(json.loads(self.client.get(EXPORT_URL).content), data)
        self.assertTrue(Job.objects.get(user=self.user, title=job.title).favourite)

    def test_a_career_with_entries_is_refused_and_untouched(self):
        Language.objects.create(user=self.user, name="French")
        r = _upload(self.client, CAREER_IMPORT_URL, self._job())
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self._counts(self.user), 1)

    def test_a_script_url_is_a_400_and_writes_nothing(self):
        # The portfolio links an entry's url: only what the editor accepts may land.
        r = _upload(
            self.client, CAREER_IMPORT_URL, self._job(url="javascript:alert(1)")
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("url", r.data["detail"])
        self.assertEqual(self._counts(self.user), 0)

    def test_a_bad_choice_is_a_400(self):
        r = _upload(self.client, CAREER_IMPORT_URL, self._job(job_type="pirate"))
        self.assertEqual(r.status_code, 400)
        self.assertIn("job_type", r.data["detail"])

    def test_a_missing_field_is_a_400_not_a_crash(self):
        data = {"jobs": [{"title": "Dev", "started": "2020-01-01"}]}
        r = _upload(self.client, CAREER_IMPORT_URL, data)
        self.assertEqual(r.status_code, 400)
        self.assertIn("company", r.data["detail"])

    def test_a_bad_date_is_a_400(self):
        r = _upload(self.client, CAREER_IMPORT_URL, self._job(started="01.01.2020"))
        self.assertEqual(r.status_code, 400)
        self.assertIn("01.01.2020", r.data["detail"])

    def test_two_skills_of_one_name_are_a_400(self):
        data = {"skills": [{"name": "Python"}, {"name": "Python"}]}
        r = _upload(self.client, CAREER_IMPORT_URL, data)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self._counts(self.user), 0)

    def test_a_late_failure_rolls_back_the_rows_before_it(self):
        data = {**self._job(), "languages": [{"name": "German", "fluency": "fluent?"}]}
        r = _upload(self.client, CAREER_IMPORT_URL, data)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self._counts(self.user), 0)

    def test_what_isnt_a_career_file_is_a_400(self):
        for body in (b"not json", b"[1, 2]", json.dumps({"applications": []}).encode()):
            with self.subTest(body=body):
                r = _upload(self.client, CAREER_IMPORT_URL, body)
                self.assertEqual(r.status_code, 400)
                self.assertIn("detail", r.data)

    def test_without_a_file_is_a_400(self):
        r = self.client.post(CAREER_IMPORT_URL, {}, format="multipart")
        self.assertEqual(r.status_code, 400)

    @override_settings(REST_FRAMEWORK=THROTTLED_IMPORT_RF)
    def test_it_is_throttled(self):
        self.assertEqual(
            _upload(self.client, CAREER_IMPORT_URL, self._job()).status_code, 201
        )
        self.assertEqual(
            _upload(self.client, CAREER_IMPORT_URL, self._job()).status_code, 429
        )


APPS_EXPORT_URL = "/api/jac/applications/export/"
APPS_IMPORT_URL = "/api/jac/applications/import/"


class ApplicationTransferApiTests(APITestCase):
    """GET /applications/export/ + POST /applications/import/: the applications as a file whose
    CV picks name entries by natural key, so they land on the importing user's own entries."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")
        load_sample_career(cls.user)
        cls.job = Job.objects.filter(user=cls.user).order_by("started").first()
        cls.skill = Skill.objects.filter(user=cls.user).order_by("name").first()
        posting = JobPosting.objects.create(
            user=cls.user, title="Backend Dev", posting_text="We need a backend dev."
        )
        JobPostAddress.objects.create(
            job_posting=posting, company="Beispiel GmbH", city="Berlin"
        )
        cls.sent = JobApplication.objects.create(
            user=cls.user,
            posting=posting,
            cv_content={
                "jobs": [{"id": f"job:{cls.job.pk}", "label": "Job", "pinned": True}],
                "skills": [
                    {
                        "id": f"skill:{cls.skill.pk}",
                        "label": "Skill",
                        "detail": "compact",
                    }
                ],
            },
            pinned_entries=[f"job:{cls.job.pk}"],
            cover_letter="Dear team, …",
            letter_meta={"language": "en", "subject": "Backend Dev"},
            sections_off=["certifications"],
            notes="Called on Monday.",
            deadline="2026-12-01",
            include_portfolio_link=True,
            fit=4,
            apply_url="https://jobs.example.com/apply/4711",
            apply_note="Reference DE-4711.",
            email_body="Dear team,\n\nplease find my application attached.",
            salary_note="Ask 70k.",
            status=JobApplication.StatusChoices.sent,
            delivery_method=JobApplication.DeliveryMethod.email,
            sent_at=timezone.now() - timedelta(days=3),
        )
        cls.draft = JobApplication.objects.create(user=cls.user, posting=posting)

    def setUp(self):
        self.client.force_login(self.user)
        cache.clear()

    def _export(self):
        r = self.client.get(APPS_EXPORT_URL)
        self.assertEqual(r.status_code, 200)
        return json.loads(r.content)

    def _give_other_the_career(self):
        import_career(
            self.other, json.loads(json.dumps(export_career(self.user), default=str))
        )

    def test_anonymous_is_refused(self):
        self.client.logout()
        self.assertIn(self.client.get(APPS_EXPORT_URL).status_code, (401, 403))
        self.assertIn(_upload(self.client, APPS_IMPORT_URL, {}).status_code, (401, 403))

    def test_the_file_names_entries_by_key_and_shares_the_posting(self):
        data = self._export()
        self.assertEqual(len(data["postings"]), 1)
        self.assertEqual([a["posting"] for a in data["applications"]], [0, 0])
        sent = data["applications"][0]
        row = sent["cv_content"]["jobs"][0]
        self.assertNotIn("id", row)
        self.assertEqual(
            row["ref"],
            ["job", self.job.title, self.job.company, self.job.started.isoformat()],
        )
        self.assertEqual(
            sent["cv_content"]["skills"][0]["ref"], ["skill", self.skill.name]
        )
        self.assertEqual(sent["pinned_entries"], [row["ref"]])
        self.assertEqual(data["postings"][0]["address"]["company"], "Beispiel GmbH")

    def test_only_the_users_own_applications(self):
        make_application(self.other)
        self.assertEqual(len(self._export()["applications"]), 2)

    def test_the_file_round_trips_onto_the_other_users_entries(self):
        data = self._export()
        self._give_other_the_career()
        self.client.force_login(self.other)
        with patch("jac.views.generate_run") as task:
            r = _upload(self.client, APPS_IMPORT_URL, data)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r.data["created"], {"postings": 1, "applications": 2})
        self.assertEqual(r.data["warnings"], [])
        task.apply_async.assert_not_called()  # an import queues no run
        self.assertFalse(GenerationRun.objects.exists())
        self.assertEqual(self._export(), data)
        imported = JobApplication.objects.get(user=self.other, status="sent")
        self.assertTrue(imported.include_portfolio_link)
        self.assertEqual(imported.fit, 4)
        self.assertEqual(imported.apply_url, "https://jobs.example.com/apply/4711")
        self.assertEqual(imported.apply_note, "Reference DE-4711.")
        self.assertTrue(imported.email_body.startswith("Dear team,"))
        self.assertEqual(imported.salary_note, "Ask 70k.")
        job = Job.objects.get(user=self.other, title=self.job.title)
        self.assertEqual(imported.pinned_entries, [f"job:{job.pk}"])
        self.assertEqual(imported.cv_content["jobs"][0]["id"], f"job:{job.pk}")

    def test_an_entry_the_career_lacks_is_left_out_with_a_warning(self):
        data = self._export()
        self._give_other_the_career()
        Skill.objects.filter(user=self.other, name=self.skill.name).delete()
        self.client.force_login(self.other)
        r = _upload(self.client, APPS_IMPORT_URL, data)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(len(r.data["warnings"]), 1)
        self.assertIn("1 CV entry", r.data["warnings"][0])
        imported = JobApplication.objects.get(user=self.other, status="sent")
        self.assertEqual(imported.cv_content["skills"], [])

    def test_with_applications_already_it_is_refused(self):
        data = self._export()
        r = _upload(self.client, APPS_IMPORT_URL, data)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(JobApplication.objects.filter(user=self.user).count(), 2)

    def test_without_a_career_it_is_refused(self):
        data = self._export()
        self.client.force_login(self.other)
        r = _upload(self.client, APPS_IMPORT_URL, data)
        self.assertEqual(r.status_code, 409)
        self.assertIn("career", r.data["detail"])

    def test_a_bad_status_is_a_400_and_writes_nothing(self):
        data = self._export()
        data["applications"][1]["status"] = "hired"
        self._give_other_the_career()
        self.client.force_login(self.other)
        r = _upload(self.client, APPS_IMPORT_URL, data)
        self.assertEqual(r.status_code, 400)
        self.assertIn("status", r.data["detail"])
        self.assertFalse(JobPosting.objects.filter(user=self.other).exists())
        self.assertFalse(JobApplication.objects.filter(user=self.other).exists())

    def test_a_posting_index_outside_the_file_is_a_400(self):
        data = self._export()
        data["applications"][0]["posting"] = 5
        self._give_other_the_career()
        self.client.force_login(self.other)
        self.assertEqual(_upload(self.client, APPS_IMPORT_URL, data).status_code, 400)

    def test_a_career_file_is_not_an_applications_file(self):
        self._give_other_the_career()
        self.client.force_login(self.other)
        career = json.loads(self.client.get(EXPORT_URL).content)
        r = _upload(self.client, APPS_IMPORT_URL, career)
        self.assertEqual(r.status_code, 400)
        self.assertIn("applications file", r.data["detail"])


class ApplicationTransitionApiTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()

    def setUp(self):
        self.client.force_login(self.user)
        self.application = make_application(self.user)
        self.url = f"{APPS_URL}{self.application.pk}/transition/"

    def test_a_legal_move_goes_through(self):
        r = self.client.post(self.url, {"to": "approved"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["status"], "approved")

    def test_the_side_fields_are_stored_stripped(self):
        self.application.status = JobApplication.StatusChoices.approved
        self.application.save()
        r = self.client.post(
            self.url,
            {"to": "sent", "delivery_method": " email "},
            format="json",
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["delivery_method"], "email")

    def test_an_illegal_move_is_a_400_on_to(self):
        r = self.client.post(self.url, {"to": "sent"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("to", r.data)

    def test_a_body_that_isnt_an_object_is_a_400(self):
        r = self.client.post(self.url, "[1, 2]", content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_values_that_arent_text_are_a_400(self):
        for field, body in (
            ("to", {}),
            ("to", {"to": 5}),
            ("to", {"to": ["approved"]}),
            ("delivery_method", {"to": "approved", "delivery_method": 5}),
            ("response_outcome", {"to": "approved", "response_outcome": 5}),
            ("note", {"to": "approved", "note": ["x"]}),
        ):
            r = self.client.post(self.url, body, format="json")
            self.assertEqual(r.status_code, 400, body)
            self.assertIn(field, r.data)
        self.application.refresh_from_db()
        self.assertEqual(self.application.status, JobApplication.StatusChoices.draft)


class BulkActionShapeTests(APITestCase):
    URL = "/api/jac/skills/bulk/"

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.skill = Skill.objects.create(user=cls.user, name="Python")
        cls.domain = Domain.objects.create(user=cls.user, name="Backend")

    def setUp(self):
        self.client.force_login(self.user)

    def _patch_domains(self, **body):
        return self.client.post(
            self.URL,
            {"action": "patch_domains", "ids": [self.skill.pk], **body},
            format="json",
        )

    def test_a_body_that_isnt_an_object_is_a_400(self):
        r = self.client.post(self.URL, "[1, 2]", content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_domain_lists_that_arent_lists_of_ids_are_a_400(self):
        for body in ({"add": 5}, {"remove": 5}, {"add": [[1]]}, {"add": ["x"]}):
            self.assertEqual(self._patch_domains(**body).status_code, 400, body)

    def test_a_real_domain_list_still_works(self):
        r = self._patch_domains(add=[self.domain.pk])
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(list(self.skill.domains.all()), [self.domain])


# --- [fullstack]-domain-manager: rename, merge and delete a domain -------------------------

DOMAINS_URL = "/api/jac/domains/"


class DomainManageApiTests(APITestCase):
    """The user's own domains can be renamed (PATCH), merged into another (`merge/`) or deleted;
    a default is at most a merge's target. `uses` is what makes a typo stand out in the list."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")
        system, _ = User.objects.get_or_create(
            username=dj_settings.SYSTEM_USER_USERNAME, defaults={"is_active": False}
        )
        cls.fashion = Domain.objects.create(user=cls.user, name="fashion")
        cls.typo = Domain.objects.create(user=cls.user, name="fahio")
        cls.music = Domain.objects.create(user=system, name="music")
        cls.theirs = Domain.objects.create(user=cls.other, name="audio")

    def setUp(self):
        self.client.force_login(self.user)

    def _tag_everything(self, domain):
        """One entry of every kind that carries domains, each tagged with `domain`."""
        entries = [
            Job.objects.create(
                user=self.user, title="Dev", company="Acme", started="2020-01-01"
            ),
            Project.objects.create(user=self.user, name="Shop"),
            Education.objects.create(
                user=self.user, institution="FU Berlin", started="2012-10-01"
            ),
            Certification.objects.create(user=self.user, name="AWS SAA", issuer="AWS"),
            Skill.objects.create(user=self.user, name="Python"),
            PortfolioBlock.objects.create(user=self.user, kind="text", body="hi"),
        ]
        for entry in entries:
            entry.domains.add(domain)
        return entries

    def _merge(self, source, into):
        return self.client.post(
            f"{DOMAINS_URL}{source.pk}/merge/", {"into": into}, format="json"
        )

    def _rename(self, domain, name):
        return self.client.patch(
            f"{DOMAINS_URL}{domain.pk}/", {"name": name}, format="json"
        )

    def _uses(self):
        r = self.client.get(DOMAINS_URL)
        self.assertEqual(r.status_code, 200, r.data)
        return {d["name"]: d["uses"] for d in r.data["results"]}

    # merge

    def test_a_merge_moves_every_link_and_deletes_the_source(self):
        entries = self._tag_everything(self.typo)
        entries[0].domains.add(self.fashion)  # had both: keeps one link
        r = self._merge(self.typo, self.fashion.pk)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["id"], self.fashion.pk)
        self.assertEqual(r.data["uses"], len(entries))
        self.assertFalse(Domain.objects.filter(pk=self.typo.pk).exists())
        for entry in entries:
            with self.subTest(entry=type(entry).__name__):
                self.assertEqual(list(entry.domains.all()), [self.fashion])

    def test_a_merge_into_a_default_works(self):
        job, *_ = self._tag_everything(self.typo)
        r = self._merge(self.typo, self.music.pk)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data["is_default"])
        self.assertEqual(list(job.domains.all()), [self.music])
        self.assertFalse(Domain.objects.filter(pk=self.typo.pk).exists())

    def test_a_default_or_someone_elses_domain_cant_be_merged(self):
        for source in (self.music, self.theirs):
            with self.subTest(source=source.name):
                self.assertEqual(self._merge(source, self.fashion.pk).status_code, 404)
        self.assertEqual(
            Domain.objects.filter(pk__in=[self.music.pk, self.theirs.pk]).count(), 2
        )

    def test_a_merge_into_itself_is_a_400(self):
        r = self._merge(self.typo, self.typo.pk)
        self.assertEqual(r.status_code, 400)
        self.assertIn("into", r.data)
        self.assertTrue(Domain.objects.filter(pk=self.typo.pk).exists())

    def test_a_merge_into_a_domain_the_user_cant_see_is_a_400(self):
        for into in (self.theirs.pk, 0, "x", None, True):
            with self.subTest(into=into):
                self.assertEqual(self._merge(self.typo, into).status_code, 400)
        self.assertTrue(Domain.objects.filter(pk=self.typo.pk).exists())

    def test_a_merge_carries_the_name_into_portfolio_links(self):
        link = PortfolioLink.objects.create(
            user=self.user, slug="for-acme", content={"domains": ["Fahio", "fashion"]}
        )
        self._merge(self.typo, self.fashion.pk)
        link.refresh_from_db()
        self.assertEqual(link.content["domains"], ["fashion"])

    # rename

    def test_a_rename_answers_with_the_new_name_and_its_uses(self):
        self._tag_everything(self.typo)
        r = self._rename(self.typo, "fashion design")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data["name"], r.data["uses"]), ("fashion design", 6))

    def test_a_rename_to_a_name_the_user_already_sees_is_a_400(self):
        for name in ("Fashion", " MUSIC "):
            with self.subTest(name=name):
                r = self._rename(self.typo, name)
                self.assertEqual(r.status_code, 400)
                self.assertIn("merge into it", r.data["name"][0])
        self.typo.refresh_from_db()
        self.assertEqual(self.typo.name, "fahio")

    def test_a_rename_may_change_its_own_case_and_take_someone_elses_name(self):
        self.assertEqual(self._rename(self.typo, "Fahio").status_code, 200)
        self.assertEqual(self._rename(self.typo, "Audio").status_code, 200)

    def test_a_new_domain_with_a_name_the_user_already_sees_is_a_400(self):
        r = self.client.post(DOMAINS_URL, {"name": "Music"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("pick it", r.data["name"][0])

    def test_a_rename_carries_the_name_into_portfolio_links(self):
        link = PortfolioLink.objects.create(
            user=self.user, slug="for-acme", content={"domains": ["fahio", "music"]}
        )
        self._rename(self.typo, "fashion design")
        link.refresh_from_db()
        self.assertEqual(link.content["domains"], ["fashion design", "music"])

    # delete and uses

    def test_a_delete_untags_every_entry(self):
        entries = self._tag_everything(self.typo)
        r = self.client.delete(f"{DOMAINS_URL}{self.typo.pk}/")
        self.assertEqual(r.status_code, 204)
        for entry in entries:
            with self.subTest(entry=type(entry).__name__):
                self.assertFalse(entry.domains.exists())

    def test_uses_counts_the_users_own_entries_across_every_kind(self):
        self._tag_everything(self.typo)
        # A second job: per-kind counts add up, they don't multiply.
        ops = Job.objects.create(
            user=self.user, title="Ops", company="Acme", started="2021-01-01"
        )
        ops.domains.add(self.typo, self.music)
        theirs = Job.objects.create(
            user=self.other, title="Dev", company="Beta", started="2020-01-01"
        )
        theirs.domains.add(self.music)
        uses = self._uses()
        self.assertEqual((uses["fahio"], uses["music"], uses["fashion"]), (7, 1, 0))


# --- [fullstack]-claude-connector: the jac connector, the only way Claude reaches jac ---------

SKILL_URL = "/api/jac/skill/"
MCP_URL = "/api/jac/mcp/"


def _letter(words=200, word="Wort"):
    return " ".join([word] * words)


class _McpCase(APITestCase):
    """A user with a small career and a token, talking JSON-RPC over one POST, as Claude's
    connector does (MCP Streamable HTTP, stateless, plain JSON answers)."""

    _next_id = 0

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")
        cls.python = Skill.objects.create(user=cls.user, name="Python")
        cls.job = Job.objects.create(
            user=cls.user, title="Backend Dev", company="Acme", started="2020-01-01"
        )
        cls.job.skills.add(cls.python)
        cls.master = Education.objects.create(
            user=cls.user,
            institution="FU Berlin",
            started="2012-10-01",
            ended="2017-09-30",
            degree_level=Education.DegreeLevel.master,
        )
        cls.theirs = Skill.objects.create(user=cls.other, name="Theirs")

    def setUp(self):
        cache.clear()  # scoped-throttle history lives in the default cache
        self.token, self.key = mint_token(self.user, "test")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.key}")

    def _payload(self, **kw):
        return {
            "posting": {
                "text": "Wir suchen eine:n Backend-Entwickler:in. Sie arbeiten mit Python.",
                "title": "Backend-Entwickler:in",
                "language": "de",
                "company": "Beispiel GmbH",
                "contact_name": "Frau Muster",
            },
            "entries": [f"job:{self.job.pk}", f"skill:{self.python.pk}"],
            "letter": {"body": _letter(), "tone": "formal"},
            **kw,
        }

    def _rpc(self, method, params=None, url=MCP_URL, **extra):
        self._next_id += 1
        msg = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            msg["params"] = params
        return self.client.post(
            url,
            json.dumps(msg),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
            **extra,
        )

    def _call(self, name, arguments=None):
        """A tools/call: (the result's parsed JSON, isError)."""
        r = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertNotIn("error", body, body)
        result = body["result"]
        (content,) = result["content"]
        self.assertEqual(content["type"], "text")
        return json.loads(content["text"]), result.get("isError", False)

    def _career(self):
        data, is_error = self._call("get_career")
        self.assertFalse(is_error, data)
        return data["career"]

    def _save(self, **kw):
        """save_application with the default payload: (the answer, isError)."""
        return self._call("save_application", self._payload(**kw))


class ConnectorTokenTests(_McpCase):
    """The token opens the connector and nothing else."""

    def test_the_token_marks_itself_used(self):
        self._career()
        self.token.refresh_from_db()
        self.assertIsNotNone(self.token.last_used_at)

    def test_a_made_up_token_is_a_401(self):
        self.client.credentials(HTTP_AUTHORIZATION="Bearer jac_nope")
        self.assertEqual(self._rpc("ping").status_code, 401)

    def test_the_token_does_not_open_the_rest_of_the_api(self):
        """The change log's undo and keep are the user's, in jac: Claude undoes over the
        connector, and can't keep (delete) a batch at all."""
        batch = CareerChange.objects.create(user=self.user, changes=[], stamps={})
        for method, url in (
            ("get", APPS_URL),
            ("get", "/api/jac/cv/entries/"),
            ("get", "/api/llm/configs/"),
            ("get", f"{SKILL_URL}career/changes/"),
            ("post", f"{SKILL_URL}career/changes/{batch.pk}/undo/"),
            ("delete", f"{SKILL_URL}career/changes/{batch.pk}/"),
            ("delete", f"{SKILL_URL}career/changes/"),
        ):
            with self.subTest(method=method, url=url):
                r = getattr(self.client, method)(url)
                self.assertIn(r.status_code, (401, 403))
        self.assertTrue(CareerChange.objects.filter(pk=batch.pk).exists())

    def test_a_token_cannot_mint_tokens_or_download(self):
        r = self.client.post(f"{SKILL_URL}tokens/", {"name": "more"}, format="json")
        self.assertIn(r.status_code, (401, 403))
        self.assertIn(self.client.get(f"{SKILL_URL}bundle/").status_code, (401, 403))

    def test_only_the_hash_is_stored(self):
        self.assertNotEqual(self.token.key_hash, self.key)
        self.assertNotIn(self.key, self.token.key_hash)
        self.assertEqual(self.token.prefix, self.key[:12])

    def test_file_mode_is_gone(self):
        """The connector is the only way in: the script's endpoints and the career file are
        gone, on the token and on the session alike."""
        gone = (
            ("get", f"{SKILL_URL}career/"),
            ("get", f"{SKILL_URL}review/"),
            ("get", f"{SKILL_URL}career/file/"),
            ("post", f"{SKILL_URL}applications/"),
            ("post", f"{SKILL_URL}career/changes/"),
        )
        for method, url in gone:
            with self.subTest(url=url, on="token"):
                r = getattr(self.client, method)(url, {}, format="json")
                self.assertIn(r.status_code, (401, 403, 404, 405))
        self.client.credentials()
        self.client.force_login(self.user)
        for method, url in gone:
            with self.subTest(url=url, on="session"):
                r = getattr(self.client, method)(url, {}, format="json")
                self.assertIn(r.status_code, (404, 405))


class SkillTokenManagementTests(APITestCase):
    """Minting, listing and revoking happen on the session, in Account → LLM, under
    Connectors."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")

    def setUp(self):
        cache.clear()
        self.client.force_login(self.user)

    def _create(self, **body):
        return self.client.post(
            f"{SKILL_URL}tokens/", {"transfer_consent": True, **body}, format="json"
        )

    def _connector_answers(self, key) -> int:
        """The status the connector gives this key, outside the session."""
        self.client.logout()
        return self.client.post(
            MCP_URL,
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key}",
        ).status_code

    def test_no_token_without_consent(self):
        """A token hands the career to Claude, and so to Anthropic, also outside the EU: the
        same Art. 49 consent as an API key, before the token exists."""
        for body in ({"name": "laptop"}, {"name": "laptop", "transfer_consent": False}):
            with self.subTest(body=body):
                r = self.client.post(f"{SKILL_URL}tokens/", body, format="json")
                self.assertEqual(r.status_code, 400)
                self.assertIn("transfer_consent", r.data)
        self.assertFalse(AccessToken.objects.filter(user=self.user).exists())

    def test_the_consent_is_stamped_on_the_token(self):
        before = timezone.now()
        r = self._create(name="laptop")
        self.assertEqual(r.status_code, 201, r.data)
        token = AccessToken.objects.get(pk=r.data["id"])
        self.assertGreaterEqual(token.transfer_consent_at, before)
        self.assertIsNotNone(r.data["transfer_consent_at"])

    def test_a_token_needs_no_flag_once_agreed(self):
        """Agreed once in the Connectors section, kept: the next token asks nothing."""
        r = self.client.post(f"{SKILL_URL}consent/")
        self.assertEqual(r.status_code, 201, r.data)
        r = self.client.post(f"{SKILL_URL}tokens/", {"name": "laptop"}, format="json")
        self.assertEqual(r.status_code, 201, r.data)

    def test_the_flag_records_the_consent(self):
        self._create(name="laptop")
        self.assertIsNotNone(self.client.get(f"{SKILL_URL}consent/").data["given_at"])

    def test_withdrawing_revokes_every_token(self):
        _, key = mint_token(self.user)
        self._create(name="laptop")
        r = self.client.delete(f"{SKILL_URL}consent/")
        self.assertEqual(r.status_code, 204)
        self.assertFalse(AccessToken.objects.filter(user=self.user).exists())
        self.assertIsNone(self.client.get(f"{SKILL_URL}consent/").data["given_at"])
        r = self.client.post(f"{SKILL_URL}tokens/", {"name": "x"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self._connector_answers(key), 401)

    def test_a_token_cannot_give_or_withdraw_the_consent(self):
        _, key = mint_token(self.user)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
        for method in ("post", "delete"):
            with self.subTest(method=method):
                r = getattr(self.client, method)(f"{SKILL_URL}consent/")
                self.assertIn(r.status_code, (401, 403))

    def test_the_key_comes_back_once(self):
        r = self._create(name="laptop")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertTrue(r.data["key"].startswith("jac_"))
        listed = self.client.get(f"{SKILL_URL}tokens/").data["results"]
        self.assertEqual([t["name"] for t in listed], ["laptop"])
        self.assertNotIn("key", listed[0])

    def test_revoking_ends_the_token(self):
        token, key = mint_token(self.user)
        r = self.client.delete(f"{SKILL_URL}tokens/{token.pk}/")
        self.assertEqual(r.status_code, 204)
        self.assertEqual(self._connector_answers(key), 401)

    def test_someone_elses_token_is_a_404(self):
        token, _ = mint_token(self.other)
        r = self.client.delete(f"{SKILL_URL}tokens/{token.pk}/")
        self.assertEqual(r.status_code, 404)
        self.assertTrue(AccessToken.objects.filter(pk=token.pk).exists())

    def test_the_number_of_tokens_is_capped(self):
        for _ in range(AccessToken.MAX_PER_USER):
            mint_token(self.user)
        r = self._create(name="one more")
        self.assertEqual(r.status_code, 400)
        # The zip mints nothing, so the cap doesn't stand in its way.
        self.assertEqual(self.client.get(f"{SKILL_URL}bundle/").status_code, 200)


class SkillTokenPortfolioSwitchTests(APITestCase):
    """Whether a token may change the public portfolio: off unless the user ticks it when the
    token is made, switchable later in the Connectors section. Session only, and only the
    user's own tokens."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.other = make_user("bob")

    def setUp(self):
        cache.clear()
        self.client.force_login(self.user)

    def _create(self, **body):
        return self.client.post(
            f"{SKILL_URL}tokens/", {"transfer_consent": True, **body}, format="json"
        )

    def _switch(self, token, allowed):
        return self.client.patch(
            f"{SKILL_URL}tokens/{token.pk}/",
            {"may_edit_portfolio": allowed},
            format="json",
        )

    def test_a_new_token_may_not_change_the_portfolio(self):
        r = self._create(name="laptop")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIs(r.data["may_edit_portfolio"], False)
        self.assertFalse(AccessToken.objects.get(pk=r.data["id"]).may_edit_portfolio)
        token, _ = mint_token(self.user)
        self.assertFalse(token.may_edit_portfolio)

    def test_the_box_ticked_when_it_is_made(self):
        r = self._create(name="laptop", may_edit_portfolio=True)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertIs(r.data["may_edit_portfolio"], True)
        self.assertTrue(AccessToken.objects.get(pk=r.data["id"]).may_edit_portfolio)
        self.assertTrue(r.data["key"].startswith("jac_"))

    def test_the_list_shows_the_switch(self):
        mint_token(self.user, "on", may_edit_portfolio=True)
        mint_token(self.user, "off")
        rows = self.client.get(f"{SKILL_URL}tokens/").data["results"]
        self.assertEqual(
            {t["name"]: t["may_edit_portfolio"] for t in rows},
            {"on": True, "off": False},
        )

    def test_a_patch_switches_it_on_and_off_and_asks_nothing_again(self):
        token, _ = mint_token(self.user, "laptop")
        for allowed in (True, False):
            with self.subTest(allowed=allowed):
                r = self._switch(token, allowed)
                self.assertEqual(r.status_code, 200, r.data)
                self.assertIs(r.data["may_edit_portfolio"], allowed)
                self.assertNotIn("key", r.data)
                token.refresh_from_db()
                self.assertIs(token.may_edit_portfolio, allowed)

    def test_a_patch_changes_nothing_but_the_name_and_the_switch(self):
        token, key = mint_token(self.user, "laptop")
        r = self.client.patch(
            f"{SKILL_URL}tokens/{token.pk}/",
            {
                "name": "phone",
                "may_edit_portfolio": True,
                "prefix": "jac_forged00",
                "transfer_consent_at": "2020-01-01T00:00:00Z",
            },
            format="json",
        )
        self.assertEqual(r.status_code, 200, r.data)
        was = token.transfer_consent_at
        token.refresh_from_db()
        self.assertEqual(token.name, "phone")
        self.assertTrue(token.may_edit_portfolio)
        self.assertEqual(token.prefix, key[:12])
        self.assertEqual(token.transfer_consent_at, was)

    def test_put_is_not_offered(self):
        token, _ = mint_token(self.user)
        r = self.client.put(
            f"{SKILL_URL}tokens/{token.pk}/",
            {"name": "x", "may_edit_portfolio": True},
            format="json",
        )
        self.assertEqual(r.status_code, 405)

    def test_someone_elses_token_is_a_404(self):
        token, _ = mint_token(self.other)
        self.assertEqual(self._switch(token, True).status_code, 404)
        token.refresh_from_db()
        self.assertFalse(token.may_edit_portfolio)

    def test_a_token_cannot_allow_itself(self):
        token, key = mint_token(self.user)
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
        self.assertIn(self._switch(token, True).status_code, (401, 403))
        token.refresh_from_db()
        self.assertFalse(token.may_edit_portfolio)


class SkillDownloadTests(APITestCase):
    """The skill the user uploads to Claude: one file that points at the connector. The rules
    stay on the server, so the upload never goes stale."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        cls.skill = Skill.objects.create(user=cls.user, name="Quetzalcoatl")

    def setUp(self):
        self.client.force_login(self.user)

    def test_anonymous_is_refused(self):
        self.client.logout()
        self.assertIn(self.client.get(f"{SKILL_URL}bundle/").status_code, (401, 403))

    def test_the_bundle_is_one_file_that_points_at_the_connector(self):
        r = self.client.get(f"{SKILL_URL}bundle/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/zip")
        z = zipfile.ZipFile(io.BytesIO(r.content))
        self.assertEqual(z.namelist(), ["jac/SKILL.md"])
        skill = z.read("jac/SKILL.md").decode()
        self.assertTrue(skill.startswith("---\nname: jac\n"))
        self.assertIn("`get_career`", skill)
        self.assertIn("`get_career_review`", skill)
        self.assertIn("from their CV", skill)
        # No rules of its own: they come with the connector, always the deployed ones.
        for rule in ("Picking the CV entries", "Rules for changes", "170 to 230 words"):
            self.assertNotIn(rule, skill)
        self.assertNotIn("Quetzalcoatl", skill)  # nothing about the user
        self.assertFalse(AccessToken.objects.exists())  # and it mints no token

    def test_the_skill_points_at_the_portfolio_too(self):
        """Its description is what makes Claude reach for it in a chat with the connector off,
        so the portfolio is named there, and the body points at the tool."""
        z = zipfile.ZipFile(io.BytesIO(self.client.get(f"{SKILL_URL}bundle/").content))
        skill = z.read("jac/SKILL.md").decode()
        frontmatter = skill.split("---")[1]
        self.assertIn("portfolio", frontmatter)
        self.assertIn("`get_portfolio`", skill)
        self.assertNotIn("Invent nothing", skill)  # the rules stay on the server


class ConnectorCareerTests(_McpCase):
    def test_entries_carry_ids_and_names_not_keys(self):
        data = self._career()
        job = data["entries"]["jobs"][0]
        self.assertEqual(job["id"], f"job:{self.job.pk}")
        self.assertEqual(job["skills"], ["Python"])
        edu = data["entries"]["educations"][0]
        self.assertEqual(edu["degree_level"], "master")
        self.assertTrue(edu["completed"])
        self.assertEqual(data["highest_degree"], f"education:{self.master.pk}")

    def test_only_the_users_own_entries(self):
        names = [s["name"] for s in self._career()["entries"]["skills"]]
        self.assertEqual(names, ["Python"])

    def test_educations_and_certifications_together(self):
        # Both prefetch their domains; one mixed list was a ValueError, a 500 on the career
        # for anyone with both.
        backend = Domain.objects.create(user=self.user, name="Backend")
        self.master.domains.add(backend)
        aws = Certification.objects.create(user=self.user, name="AWS SAA", issuer="AWS")
        aws.domains.add(backend)
        entries = self._career()["entries"]
        self.assertEqual(entries["educations"][0]["domains"], ["Backend"])
        self.assertEqual(entries["certifications"][0]["domains"], ["Backend"])


class ConnectorApplicationTests(_McpCase):
    """What Claude saves is an ordinary application: the editor, the fit and the export read
    it like a generated one."""

    def test_create_builds_posting_cv_and_letter_frame(self):
        data, is_error = self._save()
        self.assertFalse(is_error, data)
        app = JobApplication.objects.get(pk=data["id"])
        self.assertEqual(app.user, self.user)
        self.assertEqual(app.posting.title, "Backend-Entwickler:in")
        self.assertEqual(app.posting.language, "de")
        self.assertEqual(app.posting.address.company, "Beispiel GmbH")
        self.assertEqual(
            [e["id"] for e in app.cv_content["jobs"]], [f"job:{self.job.pk}"]
        )
        self.assertIn("Backend Dev at Acme", app.cv_content["jobs"][0]["label"])
        meta = app.letter_meta
        self.assertEqual(meta["subject"], "Bewerbung als Backend-Entwickler:in")
        self.assertIn("Frau Muster", meta["salutation"])
        self.assertEqual(meta["closing"], "Mit freundlichen Grüßen")
        self.assertEqual(meta["address_form"], "sie")
        self.assertEqual(meta["recipient"]["company"], "Beispiel GmbH")
        self.assertEqual(meta["sender"]["name"], "alice")
        self.assertTrue(data["url"].endswith(f"/applications/{app.pk}"))

    def test_the_highest_degree_is_added_and_pinned(self):
        data, _ = self._save()
        top = f"education:{self.master.pk}"
        self.assertIn(top, data["entries"])
        self.assertIn(top, data["pinned"])
        self.assertTrue(any(top in w for w in data["warnings"]))

    def test_it_shows_up_in_the_applications_list(self):
        app_id = self._save()[0]["id"]
        self.client.credentials()
        self.client.force_login(self.user)
        ids = [row["id"] for row in self.client.get(APPS_URL).data["results"]]
        self.assertIn(app_id, ids)

    def test_create_needs_posting_entries_and_letter(self):
        for field in ("posting", "entries", "letter"):
            with self.subTest(field=field):
                payload = self._payload()
                del payload[field]
                data, is_error = self._call("save_application", payload)
                self.assertTrue(is_error)
                self.assertIn(field, data["errors"])

    def test_someone_elses_entry_is_refused_by_name(self):
        data, is_error = self._save(entries=[f"skill:{self.theirs.pk}"])
        self.assertTrue(is_error)
        self.assertIn("entries", data["errors"])

    def test_warnings_tell_claude_what_to_fix(self):
        body = (
            "Sehr geehrte Frau Muster,\n\n"
            + _letter(50)
            + " du\n\nMit freundlichen Grüßen"
        )
        data, _ = self._save(letter={"body": body, "tone": "formal"})
        text = " ".join(data["warnings"])
        self.assertIn("words", text)
        self.assertIn("salutation", text)
        self.assertIn("closing", text)
        self.assertIn("du", text)

    def test_a_clean_letter_has_no_letter_warnings(self):
        data, _ = self._save(
            entries=[f"job:{self.job.pk}", f"education:{self.master.pk}"]
        )
        self.assertEqual(data["warnings"], [])

    def test_an_update_changes_only_what_is_sent(self):
        app_id = self._save()[0]["id"]
        data, is_error = self._call(
            "save_application",
            {"id": app_id, "letter": {"body": _letter(word="Neu")}},
        )
        self.assertFalse(is_error, data)
        app = JobApplication.objects.get(pk=app_id)
        self.assertTrue(app.cover_letter.startswith("Neu"))
        self.assertEqual(
            [e["id"] for e in app.cv_content["jobs"]], [f"job:{self.job.pk}"]
        )
        self.assertEqual(app.posting.title, "Backend-Entwickler:in")

    def test_read_back_round_trips(self):
        created, _ = self._save()
        data, is_error = self._call("get_application", {"id": created["id"]})
        self.assertFalse(is_error, data)
        self.assertEqual(data["entries"], created["entries"])
        self.assertEqual(data["letter"]["body"], _letter())
        self.assertEqual(data["posting"]["company"], "Beispiel GmbH")

    def test_the_list_is_the_users_own(self):
        make_application(self.other)
        own = self._save()[0]["id"]
        listed, _ = self._call("list_applications")
        self.assertEqual([row["id"] for row in listed], [own])

    def test_claude_rates_the_fit_on_its_own(self):
        """Asked "how well do I fit?", Claude saves the rating alone: nothing else changes."""
        app_id = self._save()[0]["id"]
        before = JobApplication.objects.get(pk=app_id)
        data, is_error = self._call("save_application", {"id": app_id, "fit": 4})
        self.assertFalse(is_error, data)
        self.assertEqual(data["fit"], 4)
        app = JobApplication.objects.get(pk=app_id)
        self.assertEqual(app.fit, 4)
        self.assertEqual(app.cover_letter, before.cover_letter)
        self.assertEqual(app.cv_content, before.cv_content)
        self.assertEqual(app.notes, before.notes)

    def test_the_fit_reads_back_and_lists(self):
        app_id = self._save(fit=2)[0]["id"]
        data, _ = self._call("get_application", {"id": app_id})
        self.assertEqual(data["fit"], 2)
        listed, _ = self._call("list_applications")
        self.assertEqual(listed[0]["fit"], 2)

    def test_a_fit_off_the_scale_is_refused_and_null_clears_it(self):
        app_id = self._save()[0]["id"]
        for fit in (0, 6):
            with self.subTest(fit=fit):
                data, is_error = self._call(
                    "save_application", {"id": app_id, "fit": fit}
                )
                self.assertTrue(is_error)
                self.assertIn("fit", data["errors"])
        self._call("save_application", {"id": app_id, "fit": 5})
        data, is_error = self._call("save_application", {"id": app_id, "fit": None})
        self.assertFalse(is_error, data)
        self.assertIsNone(JobApplication.objects.get(pk=app_id).fit)

    def test_the_rules_say_how_to_rate(self):
        rules = self._call("get_career")[0]["rules"]
        self.assertIn("## Rating the fit", rules)
        self.assertIn('"fit"', rules)

    # --- where to apply and the email (apply_url, apply_note, email_body) ---

    _EMAIL = (
        "Sehr geehrte Frau Muster,\n\n"
        "anbei sende ich Ihnen meine Bewerbung als Backend-Entwickler:in.\n\n"
        "Mit freundlichen Grüßen\nAlice"
    )

    def test_claude_saves_where_to_apply_and_the_email(self):
        data, is_error = self._save(
            apply_url="https://jobs.example.com/apply/4711",
            apply_note="Kennziffer DE-4711, nur über das Portal.",
            email_body=self._EMAIL,
        )
        self.assertFalse(is_error, data)
        app = JobApplication.objects.get(pk=data["id"])
        self.assertEqual(app.apply_url, "https://jobs.example.com/apply/4711")
        self.assertEqual(app.apply_note, "Kennziffer DE-4711, nur über das Portal.")
        self.assertEqual(app.email_body, self._EMAIL)

    def test_they_read_back_in_the_shape_they_were_saved(self):
        created, _ = self._save(
            apply_url="https://jobs.example.com/apply/4711",
            apply_note="Kennziffer DE-4711.",
            email_body=self._EMAIL,
        )
        data, _ = self._call("get_application", {"id": created["id"]})
        self.assertEqual(data["apply_url"], "https://jobs.example.com/apply/4711")
        self.assertEqual(data["apply_note"], "Kennziffer DE-4711.")
        self.assertEqual(data["email_body"], self._EMAIL)

    def test_the_email_alone_changes_nothing_else(self):
        app_id = self._save(apply_url="https://jobs.example.com/apply")[0]["id"]
        before = JobApplication.objects.get(pk=app_id)
        data, is_error = self._call(
            "save_application", {"id": app_id, "email_body": self._EMAIL}
        )
        self.assertFalse(is_error, data)
        app = JobApplication.objects.get(pk=app_id)
        self.assertEqual(app.email_body, self._EMAIL)
        self.assertEqual(app.apply_url, "https://jobs.example.com/apply")
        self.assertEqual(app.cover_letter, before.cover_letter)
        self.assertEqual(app.letter_meta, before.letter_meta)
        self.assertEqual(app.cv_content, before.cv_content)

    def test_the_email_carries_its_own_salutation_without_a_warning(self):
        """Unlike the letter body, the email is the whole text the user pastes."""
        data, _ = self._save(
            entries=[f"job:{self.job.pk}", f"education:{self.master.pk}"],
            email_body=self._EMAIL,
        )
        self.assertEqual(data["warnings"], [])

    def test_a_bad_link_comes_back_as_a_tool_error(self):
        for url in ("not a link", "https://jobs.example.com/?" + "x" * 600):
            with self.subTest(url=url[:30]):
                data, is_error = self._save(apply_url=url)
                self.assertTrue(is_error)
                self.assertIn("apply_url", data["errors"])

    def test_a_long_ad_link_saves_instead_of_failing(self):
        """Job boards hand out links over 200 characters; the column used to stop at 200, and
        Postgres refused the row with a 500."""
        url = "https://www.stepstone.de/stellenangebote--Backend?" + "x" * 300
        payload = self._payload()
        payload["posting"]["source_url"] = url
        data, is_error = self._call("save_application", payload)
        self.assertFalse(is_error, data)
        self.assertEqual(
            JobApplication.objects.get(pk=data["id"]).posting.source_url, url
        )

    def test_claude_keeps_a_salary_estimate_and_reads_it_back(self):
        note = "Ask 72k. The ad names TV-L E13; Stufe 3 is about 62k."
        app_id = self._save()[0]["id"]
        data, is_error = self._call(
            "save_application", {"id": app_id, "salary_note": note}
        )
        self.assertFalse(is_error, data)
        self.assertEqual(JobApplication.objects.get(pk=app_id).salary_note, note)
        read, _ = self._call("get_application", {"id": app_id})
        self.assertEqual(read["salary_note"], note)

    def test_the_schema_offers_the_new_fields(self):
        r = self._rpc("tools/list")
        tools = {t["name"]: t for t in r.json()["result"]["tools"]}
        props = tools["save_application"]["inputSchema"]["properties"]
        for name in ("apply_url", "apply_note", "email_body", "salary_note"):
            with self.subTest(field=name):
                self.assertIn(name, props)
                self.assertTrue(props[name].get("description"))

    def test_the_rules_say_where_to_apply_and_how_to_write_the_email(self):
        rules = self._call("get_career")[0]["rules"]
        self.assertIn("## Where to apply and the email", rules)
        for name in ('"apply_url"', '"apply_note"', '"email_body"'):
            with self.subTest(field=name):
                self.assertIn(name, rules)

    def test_the_rules_say_how_to_estimate_the_salary(self):
        rules = self._call("get_career")[0]["rules"]
        self.assertIn("## The salary", rules)
        self.assertIn('"salary_note"', rules)


# A valid 1x1 PNG: a signature the preview must leave in jac.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


@override_settings(**own_media_roots(), PRIVATE_MEDIA_ACCEL=False)
class ConnectorPreviewTests(_McpCase):
    """The PDF preview in the Claude app (an MCP App): `save_application` and `show_application`
    name the page, the page is served as a resource, and `application_preview`, which only the
    page may call, hands it what the export card renders from, in the SPA's own shapes, and no
    more of the profile than the render reads."""

    def _tools(self):
        return {t["name"]: t for t in self._rpc("tools/list").json()["result"]["tools"]}

    def _preview(self, app_id):
        data, is_error = self._call("application_preview", {"id": app_id})
        self.assertFalse(is_error, data)
        return data

    def _as_session(self, url):
        """The SPA's own answer for the same user, to compare shapes with."""
        client = APIClient()
        client.force_login(self.user)
        r = client.get(url)
        self.assertEqual(r.status_code, 200, r.content)
        return json.loads(r.content)

    def test_save_and_show_name_the_preview_page(self):
        tools = self._tools()
        for name in ("save_application", "show_application"):
            with self.subTest(tool=name):
                meta = tools[name]["_meta"]
                self.assertEqual(meta["ui"]["resourceUri"], mcp.PREVIEW_URI)
                self.assertEqual(meta["ui/resourceUri"], mcp.PREVIEW_URI)
        # A read to continue working pops no render.
        self.assertNotIn("_meta", tools["get_application"])

    def test_the_preview_data_is_for_the_page_alone(self):
        tool = self._tools()["application_preview"]
        self.assertEqual(tool["_meta"]["ui"]["visibility"], ["app"])
        self.assertTrue(tool["annotations"]["readOnlyHint"])

    def test_initialize_names_the_resources_capability(self):
        result = self._rpc("initialize", {"protocolVersion": "2025-06-18"}).json()
        self.assertIn("resources", result["result"]["capabilities"])

    def test_resources_list_offers_the_page(self):
        (resource,) = self._rpc("resources/list").json()["result"]["resources"]
        self.assertEqual(resource["uri"], "ui://jac/preview")
        self.assertEqual(resource["mimeType"], "text/html;profile=mcp-app")
        templates = self._rpc("resources/templates/list").json()["result"]
        self.assertEqual(templates, {"resourceTemplates": []})

    def test_resources_read_serves_the_built_page(self):
        page = Path(dj_settings.MEDIA_ROOT) / "preview.html"
        page.write_text("<!doctype html><title>probe</title>")
        with patch.object(mcp, "PREVIEW_HTML", page):
            body = self._rpc("resources/read", {"uri": "ui://jac/preview"}).json()
        (content,) = body["result"]["contents"]
        self.assertEqual(content["uri"], "ui://jac/preview")
        self.assertEqual(content["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(content["text"], "<!doctype html><title>probe</title>")
        # One self-contained file: it needs no origin opened.
        self.assertEqual(content["_meta"]["ui"]["csp"], {})

    def test_an_unbuilt_page_says_so(self):
        missing = Path(dj_settings.MEDIA_ROOT) / "nowhere.html"
        with (
            patch.object(mcp, "PREVIEW_HTML", missing),
            self.assertLogs("jac.mcp", "WARNING"),
        ):
            body = self._rpc("resources/read", {"uri": "ui://jac/preview"}).json()
        self.assertIn("npm run build", body["result"]["contents"][0]["text"])

    def test_an_unknown_resource_is_not_found(self):
        body = self._rpc("resources/read", {"uri": "ui://jac/other"}).json()
        self.assertEqual(body["error"]["code"], -32002)

    def test_show_application_answers_the_summary(self):
        app_id = self._save()[0]["id"]
        data, is_error = self._call("show_application", {"id": app_id})
        self.assertFalse(is_error, data)
        self.assertEqual(data["id"], app_id)
        self.assertTrue(data["url"].endswith(f"/applications/{app_id}"))

    def test_someone_elses_application_shows_nothing(self):
        theirs = make_application(self.other)
        for name in ("show_application", "application_preview"):
            with self.subTest(tool=name):
                data, is_error = self._call(name, {"id": theirs.pk})
                self.assertTrue(is_error)
                self.assertIn("no application", data["detail"])

    def test_the_preview_data_is_what_the_spa_reads(self):
        """The page runs the export card's renderer: the application and the career come in the
        shapes of the SPA's endpoints, or the preview drifts from the export."""
        app_id = self._save()[0]["id"]
        data = self._preview(app_id)
        self.assertEqual(data["application"], self._as_session(f"{APPS_URL}{app_id}/"))
        self.assertEqual(data["career"], self._as_session("/api/jac/cv/entries/"))
        self.assertIsNone(
            data["layout"]
        )  # the system default here has no template file
        self.assertEqual(data["attachments"], 0)
        self.assertFalse(data["signature"])
        self.assertTrue(data["url"].endswith(f"/applications/{app_id}"))

    def test_the_profile_is_what_the_render_reads_and_no_more(self):
        """It goes through Anthropic: contact details and display settings, which privacy §8
        covers. The full name names the download (cv_<title>_<first last>.pdf)."""
        data = self._preview(self._save()[0]["id"])
        self.assertEqual(set(data["profile"]), set(mcp.PREVIEW_PROFILE))
        self.assertLessEqual({"first_name", "last_name"}, set(data["profile"]))
        profile = self._as_session("/api/spa/profile/")
        self.assertEqual(data["profile"], {k: profile[k] for k in mcp.PREVIEW_PROFILE})

    def test_the_signature_stays_in_jac(self):
        self.user.profile.signature.save("sig.png", ContentFile(_PNG))
        data = self._preview(self._save()[0]["id"])
        self.assertNotIn("signature", data["profile"])
        self.assertTrue(data["signature"])  # the page says the export adds it
        self.assertNotIn(base64.b64encode(_PNG).decode()[:24], json.dumps(data))

    def test_the_layout_template_comes_parsed(self):
        spec = {"version": 1, "cv": {"pages": 2}}
        layout = ApplicationLayout.objects.create(user=self.user, name="mine")
        layout.template.save("mine.json", ContentFile(json.dumps(spec).encode()))
        app_id = self._save()[0]["id"]
        JobApplication.objects.filter(pk=app_id).update(layout=layout)
        self.assertEqual(self._preview(app_id)["layout"], spec)

    def test_a_broken_layout_is_said_in_the_page(self):
        layout = ApplicationLayout.objects.create(user=self.user, name="broken")
        layout.template.save("broken.json", ContentFile(b"{nope"))
        app_id = self._save()[0]["id"]
        JobApplication.objects.filter(pk=app_id).update(layout=layout)
        with self.assertLogs("jac.mcp", "WARNING"):
            data, is_error = self._call("application_preview", {"id": app_id})
        self.assertTrue(is_error)
        self.assertIn("layout", data["detail"])

    def test_only_attachments_that_exist_are_counted(self):
        kept = CvAttachment.objects.create(
            user=self.user, file=ContentFile(b"%PDF-1.5\n", name="a.pdf")
        )
        app_id = self._save()[0]["id"]
        JobApplication.objects.filter(pk=app_id).update(attachments=[kept.pk, 999999])
        self.assertEqual(self._preview(app_id)["attachments"], 1)


def _words(n, word="built"):
    return " ".join([word] * n)


class ConnectorReviewTests(_McpCase):
    """The machine half of a review: what a script can find without judgment."""

    def _review(self):
        data, is_error = self._call("get_career_review")
        self.assertFalse(is_error, data)
        return data["review"]

    def _about(self, data, entry_id, check=None):
        return [
            f
            for f in data["findings"]
            if entry_id in f["ids"] and (check is None or f["check"] == check)
        ]

    def test_a_thin_job_that_names_skills_it_doesnt_link(self):
        docker = Skill.objects.create(user=self.user, name="Docker")
        job = Job.objects.create(
            user=self.user,
            title="Dev",
            company="Beta",
            started="2018-01-01",
            ended="2019-12-31",
            description="Built APIs in Python, shipped with docker.",
        )
        data = self._review()
        jid = f"job:{job.pk}"
        self.assertTrue(self._about(data, jid, "thin_description"))
        self.assertTrue(self._about(data, jid, "no_skills"))
        named = self._about(data, jid, "skill_named_not_linked")[0]
        self.assertIn(f"skill:{self.python.pk}", named["ids"])
        self.assertIn(f"skill:{docker.pk}", named["ids"])
        self.assertEqual(named["level"], "improve")

    def test_a_well_kept_job_has_no_findings(self):
        self.job.description = _words(30)
        self.job.save()
        self.assertEqual(self._about(self._review(), f"job:{self.job.pk}"), [])

    def test_short_names_match_only_as_written(self):
        go = Skill.objects.create(user=self.user, name="Go")
        self.job.description = _words(30) + " and we go to market"
        self.job.save()
        self.assertFalse(
            self._about(self._review(), f"skill:{go.pk}", "skill_named_not_linked")
        )
        self.job.description = _words(30) + " services written in Go"
        self.job.save()
        named = self._about(
            self._review(), f"job:{self.job.pk}", "skill_named_not_linked"
        )
        self.assertIn(f"skill:{go.pk}", named[0]["ids"])

    def test_a_skill_name_inside_a_longer_one_is_no_match(self):
        Skill.objects.create(user=self.user, name="Java")
        self.job.description = _words(30) + " JavaScript all day"
        self.job.save()
        found = self._about(
            self._review(), f"job:{self.job.pk}", "skill_named_not_linked"
        )
        self.assertEqual(found, [])

    def test_dates_that_contradict_themselves_come_first(self):
        Job.objects.create(
            user=self.user,
            title="Backwards",
            company="X",
            started="2021-01-01",
            ended="2020-01-01",
        )
        data = self._review()
        self.assertEqual(data["findings"][0]["check"], "ended_before_started")
        levels = [f["level"] for f in data["findings"]]
        self.assertEqual(
            levels, sorted(levels, key=["fix", "improve", "consider"].index)
        )
        self.assertEqual(data["counts"]["fix"], 1)

    def test_a_gap_between_education_and_the_first_job(self):
        gaps = [f for f in self._review()["findings"] if f["check"] == "gap"]
        self.assertTrue(
            any("2017-09" in f["say"] and "2020-01" in f["say"] for f in gaps)
        )

    def test_a_degree_named_but_recorded_as_not_completed(self):
        edu = Education.objects.create(
            user=self.user,
            institution="TU",
            started="2008-10-01",
            ended="2011-09-30",
            degree="B.Sc.",
        )
        found = self._about(
            self._review(), f"education:{edu.pk}", "degree_not_completed"
        )
        self.assertTrue(found)

    def test_near_duplicate_skills(self):
        a = Skill.objects.create(user=self.user, name="Node.js")
        b = Skill.objects.create(user=self.user, name="NodeJS")
        found = self._about(self._review(), f"skill:{a.pk}", "duplicate_skills")
        self.assertIn(f"skill:{b.pk}", found[0]["ids"])

    def test_a_skill_nothing_backs(self):
        lone = Skill.objects.create(user=self.user, name="Kotlin")
        found = self._about(self._review(), f"skill:{lone.pk}", "skill_unbacked")
        self.assertNotIn(f"skill:{self.python.pk}", found[0]["ids"])

    def test_only_the_users_own_career(self):
        Job.objects.create(
            user=self.other, title="Theirs", company="Y", started="2020-01-01"
        )
        self.assertNotIn("Theirs", json.dumps(self._review()))

    def test_a_skill_linked_from_its_certification_page_is_one_link(self):
        """HTML pointed at its Udemy certificate from the skill, the certificate listed no
        skills, and the review flagged both. Set from the skill's side, it's the
        certification's own list now."""
        html = Skill.objects.create(user=self.user, name="HTML")
        udemy = Certification.objects.create(
            user=self.user,
            name="Web Development",
            issuer="Udemy",
            url="https://udemy.com/c/1",
        )
        self.client.force_login(self.user)
        r = self.client.patch(
            f"/api/jac/skills/{html.pk}/",
            {"certifications": [udemy.pk]},
            format="json",
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(list(udemy.skills.all()), [html])
        data = self._review()
        self.assertFalse(self._about(data, f"skill:{html.pk}", "skill_unbacked"))
        self.assertFalse(self._about(data, f"certification:{udemy.pk}", "no_skills"))

    def test_a_project_inside_a_job_it_shares_nothing_with_isnt_that_jobs(self):
        """A co-founder role since 2016 spans every later project: dates alone proposed
        linking a music EP to it."""
        founder = Job.objects.create(
            user=self.user,
            title="Co-founder",
            company="Label",
            job_type="pt",
            started="2016-01-01",
        )
        ep = Project.objects.create(user=self.user, name="EP", started="2023-03-01")
        ep.skills.add(Skill.objects.create(user=self.user, name="Mixing"))
        self.assertFalse(
            self._about(self._review(), f"project:{ep.pk}", "project_during_job")
        )
        founder.skills.add(*ep.skills.all())
        found = self._about(self._review(), f"project:{ep.pk}", "project_during_job")
        self.assertIn(f"job:{founder.pk}", found[0]["ids"])

    def test_a_shared_domain_is_enough(self):
        label = Job.objects.create(
            user=self.user, title="A&R", company="Label", started="2016-01-01"
        )
        music = Domain.objects.create(user=self.user, name="Music")
        label.domains.add(music)
        ep = Project.objects.create(user=self.user, name="EP", started="2023-03-01")
        ep.domains.add(music)
        found = self._about(self._review(), f"project:{ep.pk}", "project_during_job")
        self.assertIn(f"job:{label.pk}", found[0]["ids"])

    def test_skill_to_skill_links_are_no_finding(self):
        """The review's own sentence said selection doesn't read them: noise on a CV review."""
        Skill.objects.create(user=self.user, name="Kotlin")
        checks = {f["check"] for f in self._review()["findings"]}
        self.assertNotIn("skill_without_relations", checks)

    def test_a_school_leaving_certificate_needs_no_skills(self):
        abitur = Education.objects.create(
            user=self.user,
            institution="Gymnasium",
            started="2000-08-01",
            ended="2008-06-30",
            degree="Abitur",
            degree_level=Education.DegreeLevel.secondary,
        )
        data = self._review()
        self.assertFalse(self._about(data, f"education:{abitur.pk}", "no_skills"))
        # The master (no skills either) still gets one.
        self.assertTrue(self._about(data, f"education:{self.master.pk}", "no_skills"))

    def test_an_unfinished_study_gets_no_description_or_skills_finding(self):
        tu = Education.objects.create(
            user=self.user, institution="TU", started="2017-10-01", ended="2019-09-30"
        )
        found = self._about(self._review(), f"education:{tu.pk}")
        self.assertEqual(
            {f["check"] for f in found} & {"no_description", "no_skills"}, set()
        )

    def test_a_status_in_the_degree_says_where_it_belongs(self):
        edu = Education.objects.create(
            user=self.user,
            institution="TU",
            started="2012-10-01",
            ended="2016-09-30",
            degree="Not completed",
        )
        (found,) = self._about(
            self._review(), f"education:{edu.pk}", "degree_not_completed"
        )
        self.assertIn("status", found["say"])
        self.assertIn("(no degree)", found["say"])
        self.assertNotIn("names a degree", found["say"])

    def test_an_empty_bio_and_website_are_named(self):
        (found,) = [
            f for f in self._review()["findings"] if f["check"] == "profile_incomplete"
        ]
        self.assertIn("bio", found["say"])
        self.assertIn("website", found["say"])
        self.user.profile.bio = "Backend developer."
        self.user.profile.website = "https://example.org"
        self.user.profile.save()
        checks = {f["check"] for f in self._review()["findings"]}
        self.assertNotIn("profile_incomplete", checks)


class ConnectorCareerChangeTests(_McpCase):
    """Edits the user agreed to: all or nothing, through the entries' own serializers, logged
    with what they replaced so a batch can be undone."""

    LOG_URL = f"{SKILL_URL}career/changes/"

    def _seen(self, obj):
        obj.refresh_from_db()
        return obj.updated_at.isoformat()

    def _apply(self, *changes, **kw):
        """apply_career_changes: (the answer, isError)."""
        return self._call("apply_career_changes", {"changes": list(changes), **kw})

    def _undo(self, pk):
        return self._call("undo_career_changes", {"id": pk})

    def _describe(self, text="- Built the billing API\n- Ran it on Kubernetes"):
        return {
            "id": f"job:{self.job.pk}",
            "seen": self._seen(self.job),
            "why": "Says what was built.",
            "set": {"description": text},
        }

    def test_a_batch_edits_creates_and_links(self):
        change = {
            **self._describe(),
            "add": {"skills": ["new:k8s"]},
            "remove": {"skills": [f"skill:{self.python.pk}"]},
        }
        new = {
            "new": "skill",
            "ref": "k8s",
            "why": "Named in the job, missing as a skill.",
            "set": {"name": "Kubernetes", "category": "technical"},
            "add": {"builds_on": [f"skill:{self.python.pk}"]},
        }
        data, is_error = self._apply(change, new)
        self.assertFalse(is_error, data)
        k8s = Skill.objects.get(user=self.user, name="Kubernetes")
        self.assertEqual(data["created"], {"new:k8s": f"skill:{k8s.pk}"})
        self.job.refresh_from_db()
        self.assertTrue(self.job.description.startswith("- Built"))
        self.assertEqual(list(self.job.skills.all()), [k8s])
        self.assertEqual(list(k8s.builds_on.all()), [self.python])
        logged = data["changes"][0]
        self.assertEqual(logged["before"]["skills"], [f"skill:{self.python.pk}"])
        self.assertEqual(logged["after"]["skills"], [f"skill:{k8s.pk}"])
        self.assertEqual(logged["label"], "Backend Dev at Acme")
        self.assertIsNone(data["changes"][1]["before"])
        self.assertEqual(data["labels"][f"skill:{k8s.pk}"], "Kubernetes")
        batch = CareerChange.objects.get(pk=data["id"])
        self.assertEqual(batch.source, CareerChange.Source.claude)

    def test_seen_from_the_career_round_trips(self):
        job = self._career()["entries"]["jobs"][0]
        data, is_error = self._apply(
            {
                "id": job["id"],
                "seen": job["updated_at"],
                "set": {"url": "https://acme.test"},
            }
        )
        self.assertFalse(is_error, data)

    def test_the_job_type_round_trips_by_the_name_career_shows(self):
        # Live, 2026-11-21: career showed it as `type`, Claude set `type`, and the import 500d.
        job = self._career()["entries"]["jobs"][0]
        self.assertNotIn("type", job)
        self.assertEqual(job["job_type"], "ft")
        data, is_error = self._apply(
            {"id": job["id"], "seen": job["updated_at"], "set": {"job_type": "ct"}}
        )
        self.assertFalse(is_error, data)
        self.assertEqual(data["changes"][0]["before"], {"job_type": "ft"})
        self.assertEqual(data["changes"][0]["after"], {"job_type": "ct"})

    def test_every_name_career_shows_is_settable_or_read_only(self):
        # What a change can't set: jac works it out, or the user edits it elsewhere in jac.
        read_only = {
            "id",
            "updated_at",
            "location",
            "projects",
            "completed",
            "years",
            "years_override",
        }
        cert = Certification.objects.create(
            user=self.user, name="AWS SAA", issuer="AWS"
        )
        Project.objects.create(user=self.user, name="Billing", job=self.job)
        Language.objects.create(user=self.user, name="Deutsch", certification=cert)
        for section, rows in self._career()["entries"].items():
            with self.subTest(section):
                self.assertTrue(rows)
                etype = rows[0]["id"].split(":")[0]
                takes = FIELDS[etype] | set(LISTS[etype]) | read_only
                self.assertEqual(set(rows[0]) - takes, set())

    def test_a_name_jac_doesnt_take_is_refused_not_a_crash(self):
        # The snapshot reads every touched field before anything else looked at the names: one
        # the model lacks was an AttributeError, and the SPA could only say "try again".
        jid, seen = f"job:{self.job.pk}", self._seen(self.job)
        bad = {
            "type": {"id": jid, "seen": seen, "set": {"type": "ft"}},
            "tools": {"id": jid, "seen": seen, "add": {"tools": ["skill:1"]}},
            "years": {
                "id": f"skill:{self.python.pk}",
                "seen": self._seen(self.python),
                "set": {"years": 3},
            },
            "completed": {
                "id": f"education:{self.master.pk}",
                "seen": self._seen(self.master),
                "set": {"completed": False},
            },
        }
        for field, change in bad.items():
            with self.subTest(field):
                data, is_error = self._apply(change)
                self.assertTrue(is_error, data)
                self.assertIn(field, data["changes"]["0"])
        data, _ = self._apply(bad["type"])
        self.assertIn("job_type", data["changes"]["0"]["type"][0])
        self.assertFalse(CareerChange.objects.exists())

    def test_a_skills_certification_is_linked_from_the_certification(self):
        """One link: `certification` on a skill is gone, and the certification's `skills`
        takes it."""
        cert = Certification.objects.create(
            user=self.user, name="Python Basics", issuer="Udemy"
        )
        skill = self._career()["entries"]["skills"][0]
        self.assertNotIn("certification", skill)
        data, is_error = self._apply(
            {
                "id": f"skill:{self.python.pk}",
                "seen": self._seen(self.python),
                "set": {"certification": f"certification:{cert.pk}"},
            }
        )
        self.assertTrue(is_error, data)
        self.assertIn("certification", data["changes"]["0"])
        data, is_error = self._apply(
            {
                "id": f"certification:{cert.pk}",
                "seen": self._seen(cert),
                "add": {"skills": [f"skill:{self.python.pk}"]},
            }
        )
        self.assertFalse(is_error, data)
        self.assertEqual(list(self.python.certifications.all()), [cert])

    def test_a_language_links_its_certification(self):
        # The serializer had no `certification`: the change was accepted and the link dropped.
        toefl = Certification.objects.create(
            user=self.user, name="TOEFL iBT", issuer="ETS"
        )
        theirs = Certification.objects.create(user=self.other, name="X", issuer="Y")
        english = Language.objects.create(user=self.user, name="English")
        data, is_error = self._apply(
            {
                "id": f"language:{english.pk}",
                "seen": self._seen(english),
                "set": {"certification": f"certification:{toefl.pk}"},
            }
        )
        self.assertFalse(is_error, data)
        english.refresh_from_db()
        self.assertEqual(english.certification, toefl)
        self.assertEqual(
            data["changes"][0]["after"], {"certification": f"certification:{toefl.pk}"}
        )
        data, is_error = self._apply(
            {
                "id": f"language:{english.pk}",
                "seen": self._seen(english),
                "set": {"certification": f"certification:{theirs.pk}"},
            }
        )
        self.assertTrue(is_error, data)
        english.refresh_from_db()
        self.assertEqual(english.certification, toefl)

    def test_a_dry_run_names_a_new_skill_by_its_ref(self):
        """A rolled-back skill's id is gone: the real apply gets another. The check showed
        skill:130, the apply made skill:135."""
        change = {**self._describe(), "add": {"skills": ["new:k8s"]}}
        new = {
            "new": "skill",
            "ref": "k8s",
            "why": "Named in the job.",
            "set": {"name": "Kubernetes", "category": "technical"},
        }
        data, is_error = self._apply(change, new, dry_run=True)
        self.assertFalse(is_error, data)
        self.assertEqual(data["created"], {})
        ids = [c["id"] for c in data["changes"]]
        self.assertIn("new:k8s", ids)
        job = next(c for c in data["changes"] if c["id"] == f"job:{self.job.pk}")
        self.assertEqual(job["after"]["skills"], [f"skill:{self.python.pk}", "new:k8s"])
        self.assertEqual(data["labels"]["new:k8s"], "Kubernetes")
        self.assertNotIn(
            "skill:", json.dumps(data).replace(f"skill:{self.python.pk}", "")
        )
        self.assertFalse(Skill.objects.filter(name="Kubernetes").exists())

    def test_a_dry_run_answers_and_changes_nothing(self):
        data, is_error = self._apply(self._describe(), dry_run=True)
        self.assertFalse(is_error, data)
        self.assertIsNone(data["id"])
        self.assertTrue(
            data["changes"][0]["after"]["description"].startswith("- Built")
        )
        self.job.refresh_from_db()
        self.assertEqual(self.job.description, "")
        self.assertFalse(CareerChange.objects.exists())

    def test_a_stale_entry_refuses_the_whole_batch(self):
        seen = self._seen(self.python)
        stale = self._describe()
        Job.objects.filter(pk=self.job.pk).update(updated_at=timezone.now())
        fine = {
            "id": f"skill:{self.python.pk}",
            "seen": seen,
            "set": {"description": "x"},
        }
        data, is_error = self._apply(fine, stale)
        self.assertTrue(is_error, data)
        self.assertEqual(data["stale"], [f"job:{self.job.pk}"])
        self.assertEqual(data["labels"], {f"job:{self.job.pk}": "Backend Dev at Acme"})
        self.assertIn("Call `get_career` again", data["detail"])
        self.python.refresh_from_db()
        self.assertEqual(self.python.description, "")

    def test_one_bad_change_applies_none(self):
        data, is_error = self._apply(
            self._describe(),
            {"new": "skill", "ref": "dup", "set": {"name": "Python"}},
        )
        self.assertTrue(is_error, data)
        self.assertIn("1", data["changes"])
        self.job.refresh_from_db()
        self.assertEqual(self.job.description, "")

    def test_what_a_change_may_not_do(self):
        jid = f"job:{self.job.pk}"
        seen = self._seen(self.job)
        bad = {
            "no seen": {"id": jid, "set": {"description": "x"}},
            "an unknown type": {"new": "posting", "ref": "p", "set": {"title": "x"}},
            "a type that isn't a name": {"new": ["job"], "ref": "p", "set": {}},
            "new with an id": {
                "new": "job",
                "ref": "j",
                "id": jid,
                "seen": seen,
                "set": {"title": "x", "company": "y", "started": "2020-01-01"},
            },
            "theirs": {
                "id": f"skill:{self.theirs.pk}",
                "seen": seen,
                "set": {"name": "x"},
            },
            "their skill": {
                "id": jid,
                "seen": seen,
                "add": {"skills": [f"skill:{self.theirs.pk}"]},
            },
            "a list via set": {"id": jid, "seen": seen, "set": {"skills": []}},
            "a field it lacks": {
                "id": jid,
                "seen": seen,
                "set": {"user": self.other.pk},
            },
            "nothing": {"id": jid, "seen": seen},
            "an unknown domain": {
                "id": jid,
                "seen": seen,
                "add": {"domains": ["Nope"]},
            },
        }
        for name, change in bad.items():
            with self.subTest(name):
                self.assertTrue(self._apply(change)[1])
        data, is_error = self._apply(self._describe(), self._describe())
        self.assertTrue(is_error)
        self.assertIn("One change per entry", json.dumps(data))
        self.assertFalse(CareerChange.objects.exists())

    def test_the_favourite_cap_holds(self):
        for n in range(Job.FAVOURITE_LIMIT):
            Job.objects.create(
                user=self.user,
                title=f"Fav {n}",
                company="F",
                started="2015-01-01",
                favourite=True,
            )
        data, is_error = self._apply(
            {
                "id": f"job:{self.job.pk}",
                "seen": self._seen(self.job),
                "set": {"favourite": True},
            }
        )
        self.assertTrue(is_error, data)

    def test_links_by_name_and_by_id(self):
        Domain.objects.create(user=self.user, name="Fintech")
        project = Project.objects.create(user=self.user, name="Billing")
        data, is_error = self._apply(
            {
                "id": f"project:{project.pk}",
                "seen": self._seen(project),
                "set": {"job": f"job:{self.job.pk}"},
                "add": {"domains": ["Fintech"]},
            },
            {
                "id": f"education:{self.master.pk}",
                "seen": self._seen(self.master),
                "set": {"degree_level": "bachelor"},
            },
        )
        self.assertFalse(is_error, data)
        project.refresh_from_db()
        self.assertEqual(project.job, self.job)
        self.assertEqual([d.name for d in project.domains.all()], ["Fintech"])
        self.master.refresh_from_db()
        self.assertEqual(self.master.degree_level, Education.DegreeLevel.bachelor)
        self.assertEqual(data["changes"][1]["before"], {"degree_level": "master"})

    def test_undo_puts_it_back_and_drops_the_new_skill(self):
        applied, _ = self._apply(
            {**self._describe(), "add": {"skills": ["new:k8s"]}},
            {"new": "skill", "ref": "k8s", "set": {"name": "Kubernetes"}},
        )
        undone, is_error = self._undo(applied["id"])
        self.assertFalse(is_error, undone)
        self.assertIsNotNone(undone["undone_at"])
        self.job.refresh_from_db()
        self.assertEqual(self.job.description, "")
        self.assertEqual(list(self.job.skills.all()), [self.python])
        self.assertFalse(Skill.objects.filter(name="Kubernetes").exists())
        self.assertTrue(self._undo(applied["id"])[1])  # once only

    def test_undo_refuses_to_overwrite_a_later_edit(self):
        batch = self._apply(self._describe())[0]["id"]
        self.job.refresh_from_db()
        self.job.description = "edited in jac"
        self.job.save()
        data, is_error = self._undo(batch)
        self.assertTrue(is_error, data)
        self.assertEqual(data["stale"], [f"job:{self.job.pk}"])
        self.job.refresh_from_db()
        self.assertEqual(self.job.description, "edited in jac")

    def test_the_spa_lists_and_undoes_on_the_session(self):
        """Account → LLM, under Connectors → Career changes: what Claude applied, undoable by
        the user."""
        batch = self._apply(self._describe())[0]["id"]
        self.client.credentials()
        self.client.force_login(self.user)
        listed = self.client.get(self.LOG_URL).data
        self.assertEqual([b["id"] for b in listed], [batch])
        self.assertEqual(listed[0]["source"], CareerChange.Source.claude)
        r = self.client.post(f"{self.LOG_URL}{batch}/undo/")
        self.assertEqual(r.status_code, 200, r.data)
        self.job.refresh_from_db()
        self.assertEqual(self.job.description, "")
        again = self.client.post(f"{self.LOG_URL}{batch}/undo/")
        self.assertEqual(again.status_code, 409)

    def test_the_spa_refuses_an_undo_over_a_later_edit(self):
        batch = self._apply(self._describe())[0]["id"]
        Job.objects.filter(pk=self.job.pk).update(updated_at=timezone.now())
        self.client.credentials()
        self.client.force_login(self.user)
        r = self.client.post(f"{self.LOG_URL}{batch}/undo/")
        self.assertEqual(r.status_code, 409, r.data)
        self.assertEqual(r.data["stale"], [f"job:{self.job.pk}"])

    def test_someone_elses_batch(self):
        theirs = CareerChange.objects.create(user=self.other, changes=[], stamps={})
        self.assertEqual(self._call("list_career_changes")[0], [])
        self.client.credentials()
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.LOG_URL).data, [])
        r = self.client.post(f"{self.LOG_URL}{theirs.pk}/undo/")
        self.assertEqual(r.status_code, 404)
        r = self.client.delete(f"{self.LOG_URL}{theirs.pk}/")
        self.assertEqual(r.status_code, 404)
        self.assertTrue(CareerChange.objects.filter(pk=theirs.pk).exists())

    def test_the_spa_keeps_a_batch(self):
        """Keep: the batch leaves the list, in jac and over the connector alike, and can't be
        undone any more. Its edits stay."""
        kept = self._apply(self._describe("- first"))[0]["id"]
        left = self._apply(self._describe("- second"))[0]["id"]
        self.client.credentials()
        self.client.force_login(self.user)
        r = self.client.delete(f"{self.LOG_URL}{kept}/")
        self.assertEqual(r.status_code, 204, r.content)
        self.assertEqual([b["id"] for b in self.client.get(self.LOG_URL).data], [left])
        self.job.refresh_from_db()
        self.assertEqual(self.job.description, "- second")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.key}")
        listed, _ = self._call("list_career_changes")
        self.assertEqual([b["id"] for b in listed], [left])
        data, is_error = self._undo(kept)
        self.assertTrue(is_error, data)

    def test_an_undone_batch_can_be_removed(self):
        batch = self._apply(self._describe())[0]["id"]
        self.client.credentials()
        self.client.force_login(self.user)
        undone = self.client.post(f"{self.LOG_URL}{batch}/undo/")
        self.assertEqual(undone.status_code, 200, undone.data)
        r = self.client.delete(f"{self.LOG_URL}{batch}/")
        self.assertEqual(r.status_code, 204, r.content)
        self.assertEqual(self.client.get(self.LOG_URL).data, [])
        self.assertFalse(CareerChange.objects.filter(pk=batch).exists())

    def test_the_spa_keeps_them_all_and_only_the_users_own(self):
        self._apply(self._describe("- first"))
        self._apply(self._describe("- second"))
        theirs = CareerChange.objects.create(user=self.other, changes=[], stamps={})
        self.client.credentials()
        self.client.force_login(self.user)
        r = self.client.delete(self.LOG_URL)
        self.assertEqual(r.status_code, 204, r.content)
        self.assertEqual(self.client.get(self.LOG_URL).data, [])
        self.assertFalse(CareerChange.objects.filter(user=self.user).exists())
        self.assertTrue(CareerChange.objects.filter(pk=theirs.pk).exists())
        self.job.refresh_from_db()
        self.assertEqual(self.job.description, "- second")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.key}")
        self.assertEqual(self._call("list_career_changes")[0], [])

    def test_the_log_keeps_the_latest_batches(self):
        for n in range(CareerChange.KEEP + 2):
            self._apply(
                {
                    "id": f"job:{self.job.pk}",
                    "seen": self._seen(self.job),
                    "set": {"url": f"https://a.test/{n}"},
                }
            )
        self.assertEqual(
            CareerChange.objects.filter(user=self.user).count(), CareerChange.KEEP
        )


class ConnectorCareerFromCvTests(_McpCase):
    """Someone new hands Claude their CV: one batch creates the entries, linked to each other
    by `new:<ref>`, and one undo takes them all out again."""

    ENTRY_MODELS = (Job, Project, Education, Certification, Language, Skill)

    def setUp(self):
        super().setUp()
        self.fresh = make_user("cara")
        _, key = mint_token(self.fresh, "test")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")

    def _apply(self, *changes, **kw):
        return self._call("apply_career_changes", {"changes": list(changes), **kw})

    def _acme(self, **set_):
        return {
            "new": "job",
            "ref": "acme",
            "why": "From the CV.",
            "set": {
                "title": "Backend Developer",
                "company": "Acme GmbH",
                "job_type": "ft",
                "started": "2019-03-01",
                "ended": "2021-05-01",
                "description": "- Built the billing API",
                **set_,
            },
            "add": {"skills": ["new:python"]},
        }

    def _python(self):
        return {
            "new": "skill",
            "ref": "python",
            "why": "From the CV.",
            "set": {
                "name": "Python",
                "category": "technical",
                "proficiency": "advanced",
            },
        }

    def _cv(self):
        """A short CV as Claude maps it, one entry of every type. A project comes before its
        job and a language before its certification: the batch's order isn't the order jac
        creates them in."""
        return [
            {
                "new": "project",
                "ref": "billing",
                "why": "From the CV.",
                "set": {"name": "Billing", "job": "new:acme"},
                "add": {"skills": ["new:python"]},
            },
            {
                "new": "language",
                "ref": "en",
                "why": "From the CV.",
                "set": {
                    "name": "English",
                    "fluency": "professional",
                    "certification": "new:toefl",
                },
            },
            self._acme(),
            {
                "new": "education",
                "ref": "fu",
                "why": "From the CV.",
                "set": {
                    "institution": "FU Berlin",
                    "field_of_study": "Informatik",
                    "degree": "M.Sc.",
                    "degree_level": "master",
                    "started": "2013-10-01",
                    "ended": "2018-09-01",
                },
                "add": {"skills": ["new:python"]},
            },
            {
                "new": "certification",
                "ref": "toefl",
                "why": "From the CV.",
                "set": {
                    "name": "TOEFL iBT",
                    "issuer": "ETS",
                    "issued_on": "2017-06-01",
                },
            },
            self._python(),
        ]

    def test_an_empty_career_reads_and_reviews(self):
        for tool in ("get_career", "get_career_review"):
            with self.subTest(tool):
                data, is_error = self._call(tool)
                self.assertFalse(is_error, data)

    def test_a_cv_becomes_linked_entries_in_one_batch(self):
        data, is_error = self._apply(*self._cv())
        self.assertFalse(is_error, data)
        job = Job.objects.get(user=self.fresh)
        project = Project.objects.get(user=self.fresh)
        education = Education.objects.get(user=self.fresh)
        toefl = Certification.objects.get(user=self.fresh)
        english = Language.objects.get(user=self.fresh)
        python = Skill.objects.get(user=self.fresh)
        self.assertEqual(
            data["created"],
            {
                "new:acme": f"job:{job.pk}",
                "new:billing": f"project:{project.pk}",
                "new:fu": f"education:{education.pk}",
                "new:toefl": f"certification:{toefl.pk}",
                "new:en": f"language:{english.pk}",
                "new:python": f"skill:{python.pk}",
            },
        )
        self.assertEqual(project.job, job)
        self.assertEqual(english.certification, toefl)
        self.assertEqual(english.fluency, Language.Fluency.professional)
        self.assertEqual(education.degree_level, Education.DegreeLevel.master)
        self.assertEqual((job.started, job.ended), (date(2019, 3, 1), date(2021, 5, 1)))
        for entry in (job, project, education):
            with self.subTest(entry=entry):
                self.assertEqual(list(entry.skills.all()), [python])
        self.assertEqual([c["before"] for c in data["changes"]], [None] * 6)
        self.assertEqual(
            {c["id"] for c in data["changes"]}, set(data["created"].values())
        )
        self.assertEqual(
            CareerChange.objects.get(pk=data["id"]).source, CareerChange.Source.claude
        )
        career = self._career()["entries"]
        self.assertEqual([j["title"] for j in career["jobs"]], ["Backend Developer"])
        self.assertEqual([s["name"] for s in career["skills"]], ["Python"])

    def test_undo_deletes_every_entry_the_batch_created(self):
        applied, _ = self._apply(*self._cv())
        undone, is_error = self._call("undo_career_changes", {"id": applied["id"]})
        self.assertFalse(is_error, undone)
        for model in self.ENTRY_MODELS:
            with self.subTest(model.__name__):
                self.assertFalse(model.objects.filter(user=self.fresh).exists())

    def test_a_dry_run_names_every_new_entry_by_its_ref(self):
        data, is_error = self._apply(*self._cv(), dry_run=True)
        self.assertFalse(is_error, data)
        self.assertIsNone(data["id"])
        self.assertEqual(data["created"], {})
        self.assertEqual(
            sorted(c["id"] for c in data["changes"]),
            sorted(f"new:{c['ref']}" for c in self._cv()),
        )
        billing = next(c for c in data["changes"] if c["id"] == "new:billing")
        self.assertEqual(billing["after"]["job"], "new:acme")
        self.assertEqual(billing["after"]["skills"], ["new:python"])
        self.assertEqual(data["labels"]["new:acme"], "Backend Developer at Acme GmbH")
        for model in self.ENTRY_MODELS:
            with self.subTest(model.__name__):
                self.assertFalse(model.objects.filter(user=self.fresh).exists())

    def test_a_new_entry_needs_what_its_type_requires(self):
        data, is_error = self._apply(
            {"new": "job", "ref": "j", "set": {"title": "Developer"}}
        )
        self.assertTrue(is_error, data)
        self.assertEqual(set(data["changes"]["0"]), {"company", "started"})
        self.assertFalse(Job.objects.filter(user=self.fresh).exists())

    def test_one_bad_new_entry_creates_none(self):
        data, is_error = self._apply(
            self._acme(), self._python(), {"new": "language", "ref": "x", "set": {}}
        )
        self.assertTrue(is_error, data)
        self.assertEqual(list(data["changes"]), ["2"])
        for model in self.ENTRY_MODELS:
            with self.subTest(model.__name__):
                self.assertFalse(model.objects.filter(user=self.fresh).exists())

    def test_new_links_only_a_ref_of_the_type_it_names(self):
        k8s = {"new": "skill", "ref": "k8s", "set": {"name": "Kubernetes"}}
        bad = {
            "a skill as a job": [
                k8s,
                {"new": "project", "ref": "p", "set": {"name": "P", "job": "new:k8s"}},
            ],
            "a job as a skill": [
                {**self._acme(), "add": {}},
                {
                    "new": "project",
                    "ref": "p",
                    "set": {"name": "P"},
                    "add": {"skills": ["new:acme"]},
                },
            ],
            "a ref nobody declared": [
                {"new": "project", "ref": "p", "set": {"name": "P", "job": "new:nope"}}
            ],
        }
        for name, changes in bad.items():
            with self.subTest(name):
                data, is_error = self._apply(*changes)
                self.assertTrue(is_error, data)
                self.assertIn(str(len(changes) - 1), data["changes"])
        self.assertFalse(Project.objects.filter(user=self.fresh).exists())

    def test_a_ref_is_unique_across_types(self):
        data, is_error = self._apply(
            {**self._acme(), "ref": "x", "add": {}},
            {"new": "skill", "ref": "x", "set": {"name": "X"}},
        )
        self.assertTrue(is_error, data)
        self.assertIn("ref", data["changes"]["1"])

    def test_an_entry_in_jac_links_a_new_one(self):
        project = Project.objects.create(user=self.fresh, name="Billing")
        project.refresh_from_db()
        data, is_error = self._apply(
            self._acme(),
            self._python(),
            {
                "id": f"project:{project.pk}",
                "seen": project.updated_at.isoformat(),
                "set": {"job": "new:acme"},
            },
        )
        self.assertFalse(is_error, data)
        project.refresh_from_db()
        self.assertEqual(project.job, Job.objects.get(user=self.fresh))

    def test_the_favourite_cap_holds_for_new_entries(self):
        skills = [
            {
                "new": "skill",
                "ref": f"s{n}",
                "set": {"name": f"S{n}", "favourite": True},
            }
            for n in range(Skill.FAVOURITE_LIMIT + 1)
        ]
        data, is_error = self._apply(*skills)
        self.assertTrue(is_error, data)
        self.assertFalse(Skill.objects.filter(user=self.fresh).exists())

    def test_the_rules_say_how_a_cv_becomes_entries(self):
        rules = self._call("get_career_review")[0]["rules"]
        self.assertIn("## Filling the career from a CV", rules)
        self.assertNotIn("You may create skills, nothing else", rules)
        for etype in FIELDS:
            with self.subTest(etype):
                self.assertIn(f"`{etype}`", rules)
        r = self._rpc("initialize", {"protocolVersion": "2025-06-18"})
        self.assertIn("from a CV", r.json()["result"]["instructions"])
        tools = {
            t["name"]: t for t in self._rpc("tools/list").json()["result"]["tools"]
        }
        self.assertIn("create", tools["apply_career_changes"]["description"])
        self.assertIn("entries it created", tools["undo_career_changes"]["description"])
        schema = tools["apply_career_changes"]["inputSchema"]
        self.assertIn('"new": "<type>"', schema["properties"]["changes"]["description"])


class _PortfolioCase(_McpCase):
    """The public portfolio over the connector: two blocks and a few links beside the small
    career, and a block, a link and a domain of someone else's."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.backend = Domain.objects.create(user=cls.user, name="Backend")
        Domain.objects.create(user=cls.other, name="Secret")
        cls.text = PortfolioBlock.objects.create(
            user=cls.user, kind="text", title="How I work", body="Small steps.", order=1
        )
        cls.text.domains.add(cls.backend)
        # A name is all a file field needs here: the connector only says whether there is one.
        cls.photo = PortfolioBlock.objects.create(
            user=cls.user,
            kind="image",
            title="On stage",
            body="PyCon",
            image="portfolio/blocks/1/stage.png",
            alt_text="A talk",
            order=2,
        )
        cls.link = PortfolioLink.objects.create(
            user=cls.user,
            slug="acme-k7m2",
            title="For Acme",
            content={
                "featured": [f"job:{cls.job.pk}"],
                "domains": ["Backend"],
                "hide_explore": True,
            },
        )
        cls.gone = PortfolioLink.objects.create(
            user=cls.user, slug="old", revoked_at=timezone.now()
        )
        cls.app_link = PortfolioLink.objects.create(
            user=cls.user,
            slug="beispiel-x2y3",
            kind=PortfolioLink.Kind.application,
            application=make_application(cls.user),
            title="Backend",
        )
        cls.their_block = PortfolioBlock.objects.create(
            user=cls.other, kind="text", body="Not yours."
        )
        cls.their_link = PortfolioLink.objects.create(user=cls.other, slug="theirs")

    def _allow(self):
        """The token's "May change your public portfolio", switched on."""
        self.token.may_edit_portfolio = True
        self.token.save(update_fields=["may_edit_portfolio"])

    def _blocks(self):
        return PortfolioBlock.objects.filter(user=self.user)

    @staticmethod
    def _block_pk(answer) -> int:
        return int(answer["id"].partition(":")[2])


class ConnectorPortfolioReadTests(_PortfolioCase):
    """`get_portfolio` reads on any token: the rules, what's on the portfolio, and what a plan
    picks from, without a second call."""

    def _portfolio(self):
        data, is_error = self._call("get_portfolio")
        self.assertFalse(is_error, data)
        return data

    def test_it_hands_over_the_rules_with_the_portfolio(self):
        data = self._portfolio()
        self.assertIn("Invent nothing", data["rules"])
        self.assertFalse(data["rules"].startswith("---"))
        portfolio = data["portfolio"]
        self.assertEqual(portfolio["handle"], self.user.profile.handle)
        self.assertIs(portfolio["published"], False)
        self.assertEqual(portfolio["home_url"], portfolio_home_url(self.user))

    def test_the_rules_cover_the_yes_the_undo_the_remove_and_the_uploads(self):
        text = self._portfolio()["rules"]
        for phrase in (
            "noindex",
            "yes",
            "`before`",
            "`is_active: false`",
            "`revoke: true`",
            "uploaded in jac",
            "`url`",
            "Nothing private",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_it_says_whether_this_token_may_edit(self):
        self.assertIs(self._portfolio()["portfolio"]["may_edit"], False)
        self._allow()
        self.assertIs(self._portfolio()["portfolio"]["may_edit"], True)

    def test_blocks_carry_their_ids_kinds_and_domains_by_name(self):
        blocks = {b["id"]: b for b in self._portfolio()["portfolio"]["blocks"]}
        self.assertEqual(
            set(blocks), {f"block:{self.text.pk}", f"block:{self.photo.pk}"}
        )
        text = blocks[f"block:{self.text.pk}"]
        self.assertEqual(text["kind"], "text")
        self.assertEqual(text["body"], "Small steps.")
        self.assertEqual(text["domains"], ["Backend"])
        self.assertEqual(text["data"], {})
        for key in ("title", "alt_text", "links", "favourite", "order", "is_active"):
            with self.subTest(key=key):
                self.assertIn(key, text)
        photo = blocks[f"block:{self.photo.pk}"]
        self.assertIs(photo["has_image"], True)
        self.assertIs(photo["has_media"], False)
        self.assertIs(text["has_image"], False)
        # Whether there is a file, never where it is.
        self.assertNotIn("stage.png", json.dumps(photo))

    def test_manual_links_with_the_revoked_ones_marked(self):
        links = {row["id"]: row for row in self._portfolio()["portfolio"]["links"]}
        # The application's link belongs to it, and someone else's isn't listed.
        self.assertEqual(set(links), {self.link.pk, self.gone.pk})
        acme = links[self.link.pk]
        self.assertEqual(acme["slug"], "acme-k7m2")
        self.assertEqual(acme["title"], "For Acme")
        self.assertEqual(acme["featured"], [f"job:{self.job.pk}"])
        self.assertEqual(acme["domains"], ["Backend"])
        self.assertIs(acme["hide_explore"], True)
        self.assertIs(acme["is_default"], False)
        self.assertIs(acme["revoked"], False)
        self.assertEqual(acme["url"], public_portfolio_url(self.link))
        self.assertIs(links[self.gone.pk]["revoked"], True)

    def test_the_standard_page_before_anything_wrote_it(self):
        standard = self._portfolio()["portfolio"]["standard"]
        self.assertEqual(
            (standard["title"], standard["intro"], standard["featured"]), ("", "", [])
        )
        self.assertEqual(standard["url"], standard_page_url(self.user))
        self.assertIsNone(standard_page(self.user), "reading makes no row")

    def test_the_standard_page_once_written(self):
        page = PortfolioLink.objects.create(
            user=self.user,
            kind=PortfolioLink.Kind.standard,
            slug="",
            title="Hi",
            intro="Backend dev.",
            content={"featured": [f"block:{self.text.pk}"]},
        )
        portfolio = self._portfolio()["portfolio"]
        standard = portfolio["standard"]
        self.assertEqual(
            (standard["title"], standard["intro"], standard["featured"]),
            ("Hi", "Backend dev.", [f"block:{self.text.pk}"]),
        )
        self.assertNotIn(page.pk, [row["id"] for row in portfolio["links"]])

    def test_the_career_and_the_domains_to_pick_from(self):
        portfolio = self._portfolio()["portfolio"]
        index = {e["id"]: e for e in portfolio["career"]}
        self.assertEqual(
            set(index),
            {
                f"job:{self.job.pk}",
                f"skill:{self.python.pk}",
                f"education:{self.master.pk}",
            },
        )
        self.assertEqual(
            index[f"job:{self.job.pk}"],
            {"id": f"job:{self.job.pk}", "title": "Backend Dev", "subtitle": "Acme"},
        )
        self.assertIn("Backend", portfolio["domains"])
        self.assertNotIn("Secret", portfolio["domains"])


class ConnectorPortfolioSwitchTests(_PortfolioCase):
    """A token changes the portfolio only when the user allowed it for that token: every
    visitor sees what a write changes."""

    def _writes(self):
        return (
            ("save_portfolio_block", {"kind": "text", "body": "New."}),
            (
                "save_portfolio_block",
                {"id": f"block:{self.text.pk}", "title": "Changed"},
            ),
            ("save_portfolio_page", {"standard": True, "title": "Changed"}),
            ("save_portfolio_page", {"slug": "new-page", "title": "New"}),
            ("save_portfolio_page", {"id": self.link.pk, "revoke": True}),
        )

    def test_every_write_is_refused_without_the_switch(self):
        for name, args in self._writes():
            with self.subTest(tool=name, args=args):
                data, is_error = self._call(name, args)
                self.assertTrue(is_error, data)
                # It says how the user allows it.
                self.assertIn("May change your public portfolio", data["detail"])
        self.text.refresh_from_db()
        self.link.refresh_from_db()
        self.assertEqual(self.text.title, "How I work")
        self.assertIsNone(self.link.revoked_at)
        self.assertEqual(self._blocks().count(), 2)
        self.assertIsNone(standard_page(self.user))
        self.assertFalse(PortfolioLink.objects.filter(slug="new-page").exists())

    def test_the_switch_is_the_one_tokens(self):
        _, allowed = mint_token(self.user, "allowed", may_edit_portfolio=True)
        _, is_error = self._call("save_portfolio_block", {"kind": "text", "body": "a"})
        self.assertTrue(is_error)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {allowed}")
        data, is_error = self._call(
            "save_portfolio_block", {"kind": "text", "body": "b"}
        )
        self.assertFalse(is_error, data)
        self.assertEqual(self._blocks().count(), 3)


class ConnectorPortfolioBlockTests(_PortfolioCase):
    """`save_portfolio_block`: through the blocks' own serializer, live at once, answering with
    what it replaced."""

    def setUp(self):
        super().setUp()
        self._allow()

    def _save(self, **args):
        return self._call("save_portfolio_block", args)

    def test_it_creates_each_kind_claude_may_make(self):
        kinds = {
            "text": {"body": "## How I work\n\nSmall steps."},
            "quote": {
                "body": "She shipped it.",
                "data": {"by": "Jane Roe", "role": "CTO"},
            },
            "figures": {
                "data": {
                    "figures": [
                        {"value": "40 %", "label": "faster builds"},
                        {"value": "3", "label": "teams"},
                    ]
                }
            },
            "cta": {
                "body": "Let's talk.",
                "data": {"label": "Write me", "url": "mailto:me@example.org"},
            },
            "linklist": {
                "data": {
                    "items": [{"title": "My talk", "url": "https://example.org/talk"}]
                }
            },
        }
        for kind, fields in kinds.items():
            with self.subTest(kind=kind):
                data, is_error = self._save(kind=kind, **fields)
                self.assertFalse(is_error, data)
                block = self._blocks().get(pk=self._block_pk(data))
                self.assertEqual((block.kind, data["kind"]), (kind, kind))
                self.assertEqual(block.data, data["data"])
                self.assertIsNone(data["before"])
                self.assertEqual(data["url"], standard_page_url(self.user))
        quote = self._blocks().get(kind="quote")
        self.assertEqual(quote.data, {"by": "Jane Roe", "role": "CTO"})

    def test_a_change_sends_only_what_changes_and_answers_with_before(self):
        data, is_error = self._save(id=f"block:{self.text.pk}", title="How we work")
        self.assertFalse(is_error, data)
        self.text.refresh_from_db()
        self.assertEqual(self.text.title, "How we work")
        self.assertEqual(self.text.body, "Small steps.")
        self.assertEqual(data["title"], "How we work")
        self.assertEqual(data["before"]["title"], "How I work")
        self.assertEqual(data["before"]["domains"], ["Backend"])
        self.assertEqual(data["url"], standard_page_url(self.user))

    def test_saving_before_back_is_the_undo(self):
        first, is_error = self._save(
            id=f"block:{self.text.pk}",
            title="New",
            body="Other.",
            domains=[],
            favourite=True,
        )
        self.assertFalse(is_error, first)
        undone, is_error = self._save(**first["before"])
        self.assertFalse(is_error, undone)
        self.text.refresh_from_db()
        self.assertEqual(
            (self.text.title, self.text.body, self.text.favourite),
            ("How I work", "Small steps.", False),
        )
        self.assertEqual([d.name for d in self.text.domains.all()], ["Backend"])

    def test_the_id_takes_its_number_alone_too(self):
        data, is_error = self._save(id=self.text.pk, title="Plain")
        self.assertFalse(is_error, data)
        self.assertEqual(data["id"], f"block:{self.text.pk}")

    def test_domains_go_by_name_in_any_case(self):
        data, is_error = self._save(kind="text", body="New.", domains=["backend"])
        self.assertFalse(is_error, data)
        self.assertEqual(data["domains"], ["Backend"])
        block = self._blocks().get(pk=self._block_pk(data))
        self.assertEqual(list(block.domains.all()), [self.backend])

    def test_an_unknown_domain_names_the_known_ones(self):
        for names in (["Backend", "Gardening"], ["Secret"]):
            with self.subTest(names=names):
                data, is_error = self._save(kind="text", body="New.", domains=names)
                self.assertTrue(is_error, data)
                self.assertIn(names[-1], json.dumps(data["errors"]["domains"]))
                self.assertIn("Backend", data["known_domains"])
                self.assertNotIn("Secret", data["known_domains"])
        self.assertEqual(self._blocks().count(), 2)

    def test_images_and_media_are_uploaded_in_jac(self):
        for args in (
            {"kind": "image", "title": "Me"},
            {"kind": "media", "title": "My talk"},
            {"kind": "text", "body": "x", "image": "https://example.org/me.png"},
            {"id": f"block:{self.photo.pk}", "media": "https://example.org/a.mp4"},
        ):
            with self.subTest(args=args):
                data, is_error = self._save(**args)
                self.assertTrue(is_error, data)
                self.assertIn("uploaded in jac", data["detail"])
        self.assertEqual(self._blocks().count(), 2)
        self.photo.refresh_from_db()
        self.assertFalse(self.photo.media)

    def test_an_image_block_keeps_its_file(self):
        data, is_error = self._save(
            id=f"block:{self.photo.pk}", body="PyCon 2026", alt_text="Me, talking"
        )
        self.assertFalse(is_error, data)
        self.photo.refresh_from_db()
        self.assertEqual(self.photo.image.name, "portfolio/blocks/1/stage.png")
        self.assertEqual(
            (self.photo.body, self.photo.alt_text), ("PyCon 2026", "Me, talking")
        )
        self.assertIs(data["has_image"], True)

    def test_a_block_keeps_its_kind(self):
        data, is_error = self._save(
            id=f"block:{self.text.pk}", kind="quote", data={"by": "Jane"}
        )
        self.assertTrue(is_error, data)
        self.text.refresh_from_db()
        self.assertEqual(self.text.kind, "text")

    def test_a_new_block_needs_a_kind(self):
        data, is_error = self._save(body="No kind.")
        self.assertTrue(is_error, data)
        self.assertIn("kind", data["detail"])
        self.assertEqual(self._blocks().count(), 2)

    def test_what_the_kind_refuses_comes_back_by_field(self):
        for args in (
            {"kind": "figures", "data": {"figures": [{"value": "1", "label": "one"}]}},
            {"kind": "quote", "body": "Said it."},
            {"kind": "cta", "data": {"label": "Go", "url": "javascript:alert(1)"}},
            {"kind": "text", "body": ""},
        ):
            with self.subTest(args=args):
                data, is_error = self._save(**args)
                self.assertTrue(is_error, data)
                self.assertIn("errors", data)
        self.assertEqual(self._blocks().count(), 2)

    def test_switching_off_is_how_a_block_goes(self):
        data, is_error = self._save(id=f"block:{self.text.pk}", is_active=False)
        self.assertFalse(is_error, data)
        self.assertIs(data["is_active"], False)
        self.assertIs(data["before"]["is_active"], True)
        self.assertTrue(
            PortfolioBlock.objects.filter(pk=self.text.pk, is_active=False).exists()
        )

    def test_someone_elses_block_reads_like_a_missing_one(self):
        missing = PortfolioBlock.objects.order_by("-pk").first().pk + 100
        theirs, is_error = self._save(
            id=f"block:{self.their_block.pk}", body="Mine now."
        )
        self.assertTrue(is_error)
        gone, _ = self._save(id=f"block:{missing}", body="Mine now.")
        self.assertEqual(
            theirs["detail"].replace(str(self.their_block.pk), "N"),
            gone["detail"].replace(str(missing), "N"),
        )
        self.their_block.refresh_from_db()
        self.assertEqual(self.their_block.body, "Not yours.")

    def test_links_take_only_ids_get_portfolio_shows(self):
        for ids in (
            [f"skill:{self.theirs.pk}"],
            [f"block:{self.their_block.pk}"],
            ["job:999999"],
        ):
            with self.subTest(ids=ids):
                data, is_error = self._save(id=f"block:{self.text.pk}", links=ids)
                self.assertTrue(is_error, data)
                self.assertIn("links", data["errors"])
        ids = [f"job:{self.job.pk}", f"block:{self.photo.pk}"]
        data, is_error = self._save(id=f"block:{self.text.pk}", links=ids)
        self.assertFalse(is_error, data)
        self.assertEqual(data["links"], ids)


class ConnectorPortfolioPageTests(_PortfolioCase):
    """`save_portfolio_page`: the standard page, or a link the user made. Never an
    application's link, and nothing deleted: a link is revoked."""

    def setUp(self):
        super().setUp()
        self._allow()

    def _save(self, **args):
        return self._call("save_portfolio_page", args)

    def test_the_first_write_of_the_standard_page_makes_it(self):
        featured = [f"block:{self.text.pk}", f"job:{self.job.pk}"]
        data, is_error = self._save(standard=True, title="Hi", featured=featured)
        self.assertFalse(is_error, data)
        self.assertIs(data["standard"], True)
        self.assertIsNone(data["before"])
        self.assertEqual(data["featured"], featured)
        self.assertEqual(data["url"], standard_page_url(self.user))
        page = standard_page(self.user)
        self.assertEqual(page.title, "Hi")
        self.assertEqual(page.content, {"featured": featured})

    def test_a_standard_page_change_answers_with_before_which_undoes_it(self):
        self._save(standard=True, title="Hi", intro="First.")
        data, is_error = self._save(standard=True, intro="Second.")
        self.assertFalse(is_error, data)
        self.assertEqual((data["title"], data["intro"]), ("Hi", "Second."))
        before = data["before"]
        self.assertEqual(before["intro"], "First.")
        undone, is_error = self._save(
            standard=True,
            title=before["title"],
            intro=before["intro"],
            featured=before["featured"],
        )
        self.assertFalse(is_error, undone)
        self.assertEqual(standard_page(self.user).intro, "First.")
        self.assertEqual(
            PortfolioLink.objects.filter(
                user=self.user, kind=PortfolioLink.Kind.standard
            ).count(),
            1,
        )

    def test_a_refused_first_write_leaves_no_standard_page(self):
        data, is_error = self._save(standard=True, title="x" * 201)
        self.assertTrue(is_error, data)
        self.assertIn("title", data["errors"])
        self.assertIsNone(standard_page(self.user))

    def test_the_standard_page_takes_no_link_fields(self):
        for extra in (
            {"slug": "home"},
            {"domains": ["Backend"]},
            {"revoke": True},
            {"id": self.link.pk},
        ):
            with self.subTest(extra=extra):
                data, is_error = self._save(standard=True, title="Hi", **extra)
                self.assertTrue(is_error, data)
        self.assertIsNone(standard_page(self.user))

    def test_highlights_take_only_ids_get_portfolio_shows(self):
        data, is_error = self._save(standard=True, featured=[f"skill:{self.theirs.pk}"])
        self.assertTrue(is_error, data)
        self.assertIn("featured", data["errors"])
        data, is_error = self._save(
            id=self.link.pk, featured=[f"block:{self.their_block.pk}"]
        )
        self.assertTrue(is_error, data)
        self.assertIn("featured", data["errors"])
        self.link.refresh_from_db()
        self.assertEqual(self.link.content["featured"], [f"job:{self.job.pk}"])

    def test_a_link_is_created_with_a_slug(self):
        data, is_error = self._save(
            slug="Globex-K3P9",
            title="For Globex",
            intro="Hello.",
            featured=[f"job:{self.job.pk}"],
            domains=["backend"],
        )
        self.assertFalse(is_error, data)
        link = PortfolioLink.objects.get(pk=data["id"])
        self.assertEqual(
            (link.user, link.kind, link.slug),
            (self.user, PortfolioLink.Kind.manual, "globex-k3p9"),
        )
        self.assertEqual(
            link.content,
            {
                "featured": [f"job:{self.job.pk}"],
                "domains": ["Backend"],
                "hide_explore": False,
            },
        )
        self.assertIsNone(data["before"])
        self.assertEqual(data["url"], public_portfolio_url(link))

    def test_a_new_link_needs_a_free_slug(self):
        for args in ({"title": "No address"}, {"slug": "acme-k7m2", "title": "Again"}):
            with self.subTest(args=args):
                data, is_error = self._save(**args)
                self.assertTrue(is_error, data)
                self.assertIn("slug", data["errors"])

    def test_a_link_change_keeps_what_isnt_sent_and_before_undoes_it(self):
        data, is_error = self._save(id=self.link.pk, featured=[f"block:{self.text.pk}"])
        self.assertFalse(is_error, data)
        self.link.refresh_from_db()
        self.assertEqual(self.link.title, "For Acme")
        self.assertEqual(
            self.link.content,
            {
                "featured": [f"block:{self.text.pk}"],
                "domains": ["Backend"],
                "hide_explore": True,
            },
        )
        self.assertEqual(data["before"]["featured"], [f"job:{self.job.pk}"])
        undone, is_error = self._save(**data["before"])
        self.assertFalse(is_error, undone)
        self.link.refresh_from_db()
        self.assertEqual(self.link.content["featured"], [f"job:{self.job.pk}"])

    def test_revoking_takes_a_link_down_for_good(self):
        data, is_error = self._save(id=self.link.pk, revoke=True)
        self.assertFalse(is_error, data)
        self.assertIs(data["revoked"], True)
        self.assertIs(data["before"]["revoked"], False)
        self.link.refresh_from_db()
        self.assertIsNotNone(self.link.revoked_at)  # kept, as history
        data, is_error = self._save(id=self.link.pk, title="Back?")
        self.assertTrue(is_error, data)
        self.link.refresh_from_db()
        self.assertEqual(self.link.title, "For Acme")

    def test_revoke_takes_the_id_alone(self):
        for args in (
            {"revoke": True},
            {"id": self.link.pk, "revoke": True, "title": "x"},
        ):
            with self.subTest(args=args):
                data, is_error = self._save(**args)
                self.assertTrue(is_error, data)
        self.link.refresh_from_db()
        self.assertIsNone(self.link.revoked_at)

    def test_an_applications_link_is_refused(self):
        for args in (
            {"id": self.app_link.pk, "title": "Mine"},
            {"id": self.app_link.pk, "revoke": True},
        ):
            with self.subTest(args=args):
                data, is_error = self._save(**args)
                self.assertTrue(is_error, data)
                self.assertIn("application", data["detail"])
        self.app_link.refresh_from_db()
        self.assertEqual(self.app_link.title, "Backend")
        self.assertIsNone(self.app_link.revoked_at)

    def test_someone_elses_link_reads_like_a_missing_one(self):
        missing = PortfolioLink.objects.order_by("-pk").first().pk + 100
        theirs, is_error = self._save(id=self.their_link.pk, title="Mine now")
        self.assertTrue(is_error)
        gone, _ = self._save(id=missing, title="Mine now")
        self.assertEqual(
            theirs["detail"].replace(str(self.their_link.pk), "N"),
            gone["detail"].replace(str(missing), "N"),
        )
        self.their_link.refresh_from_db()
        self.assertEqual(self.their_link.title, "")

    def test_the_standard_page_is_no_link(self):
        self._save(standard=True, title="Hi")
        data, is_error = self._save(id=standard_page(self.user).pk, title="Changed")
        self.assertTrue(is_error, data)
        self.assertEqual(standard_page(self.user).title, "Hi")


class McpProtocolTests(_McpCase):
    def test_initialize_echoes_a_known_version_and_names_the_tools_capability(self):
        r = self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "claude-ai", "version": "1"},
            },
        )
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r["Content-Type"].startswith("application/json"))
        result = r.json()["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertIn("tools", result["capabilities"])
        self.assertEqual(result["serverInfo"]["name"], "jac")
        self.assertIn("get_career", result["instructions"])

    def test_an_unknown_version_gets_the_newest_one_jac_speaks(self):
        r = self._rpc("initialize", {"protocolVersion": "1999-01-01"})
        self.assertRegex(r.json()["result"]["protocolVersion"], r"^20\d\d-\d\d-\d\d$")
        self.assertNotEqual(r.json()["result"]["protocolVersion"], "1999-01-01")

    def test_a_notification_is_a_202_without_a_body(self):
        r = self.client.post(
            MCP_URL,
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            content_type="application/json",
        )
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.content, b"")

    def test_ping(self):
        self.assertEqual(self._rpc("ping").json()["result"], {})

    def test_an_unknown_method_is_a_jsonrpc_error(self):
        body = self._rpc("prompts/list").json()
        self.assertEqual(body["error"]["code"], -32601)
        self.assertEqual(body["id"], self._next_id)

    def test_broken_json_is_a_parse_error(self):
        r = self.client.post(MCP_URL, "{nope", content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"]["code"], -32700)

    def test_a_message_that_isnt_a_request_is_invalid(self):
        r = self.client.post(MCP_URL, "[]", content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"]["code"], -32600)

    def test_a_batch_answers_each_request(self):
        r = self.client.post(
            MCP_URL,
            json.dumps(
                [
                    {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                ]
            ),
            content_type="application/json",
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual([m["id"] for m in r.json()], [1, 2])

    def test_get_offers_no_stream(self):
        self.assertEqual(self.client.get(MCP_URL).status_code, 405)

    def test_the_url_works_without_its_trailing_slash(self):
        r = self._rpc("ping", url=MCP_URL.rstrip("/"))
        self.assertEqual(r.status_code, 200, r.content)

    def test_tools_list_names_every_tool_with_a_schema_and_hints(self):
        tools = self._rpc("tools/list").json()["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(
            names,
            {
                "get_career",
                "get_career_review",
                "list_applications",
                "get_application",
                "save_application",
                "show_application",
                "application_preview",
                "apply_career_changes",
                "list_career_changes",
                "undo_career_changes",
                "get_portfolio",
                "save_portfolio_block",
                "save_portfolio_page",
                "get_personality",
                "save_anecdote",
                "save_personality",
            },
        )
        for tool in tools:
            with self.subTest(tool=tool["name"]):
                self.assertEqual(tool["inputSchema"]["type"], "object")
                self.assertTrue(tool["description"])
                self.assertIn("readOnlyHint", tool["annotations"])
        read_only = {t["name"] for t in tools if t["annotations"]["readOnlyHint"]}
        self.assertEqual(
            read_only,
            {
                "get_career",
                "get_career_review",
                "list_applications",
                "get_application",
                "show_application",
                "application_preview",
                "list_career_changes",
                "get_portfolio",
                "get_personality",
            },
        )

    def test_the_instructions_name_the_portfolio(self):
        r = self._rpc("initialize", {"protocolVersion": "2025-06-18"})
        self.assertIn("`get_portfolio`", r.json()["result"]["instructions"])

    def test_the_instructions_name_the_personality(self):
        r = self._rpc("initialize", {"protocolVersion": "2025-06-18"})
        self.assertIn("`get_personality`", r.json()["result"]["instructions"])

    def test_an_unknown_tool_is_invalid_params(self):
        body = self._rpc("tools/call", {"name": "drop_tables"}).json()
        self.assertEqual(body["error"]["code"], -32602)

    def test_arguments_that_arent_an_object_are_invalid_params(self):
        body = self._rpc(
            "tools/call", {"name": "get_application", "arguments": [1]}
        ).json()
        self.assertEqual(body["error"]["code"], -32602)

    def test_the_rules_name_every_tool(self):
        """The rules get_career and get_career_review hand over are Claude's whole manual: they
        have to say which tool does what."""
        from jac.skill import RULES_DIR

        text = "".join(path.read_text() for path in sorted(RULES_DIR.glob("*.md")))
        tools = self._rpc("tools/list").json()["result"]["tools"]
        for tool in tools:
            app_only = tool.get("_meta", {}).get("ui", {}).get("visibility") == ["app"]
            with self.subTest(tool=tool["name"]):
                # A tool only the preview page calls is none of Claude's business.
                self.assertEqual(
                    f"`{tool['name']}`" in text,
                    not app_only,
                    f"the rules {'name' if app_only else 'never name'} {tool['name']}",
                )

    def test_every_tool_the_text_names_is_one_claude_sees(self):
        """The other way round: what Claude reads (the rules, the skill, the instructions, the
        tool descriptions) names no tool its list lacks, none only the preview page sees and
        none that's gone. A name shaped like a tool is a tool, or a field one of them takes."""
        from jac.skill import RULES_DIR, SKILL_DIR

        def fields(node):
            if isinstance(node, dict):
                yield from node.get("properties", {})
                for value in node.values():
                    yield from fields(value)
            elif isinstance(node, list):
                for value in node:
                    yield from fields(value)

        tools = self._rpc("tools/list").json()["result"]["tools"]
        seen = {
            t["name"]
            for t in tools
            if t.get("_meta", {}).get("ui", {}).get("visibility") != ["app"]
        }
        taken = {name for t in tools for name in fields(t["inputSchema"])}
        init = self._rpc("initialize", {"protocolVersion": "2025-06-18"}).json()
        texts = {path.name: path.read_text() for path in sorted(RULES_DIR.glob("*.md"))}
        texts["SKILL.md"] = (SKILL_DIR / "SKILL.md").read_text()
        texts["instructions"] = init["result"]["instructions"]
        texts.update({f"{t['name']} description": t["description"] for t in tools})
        named = re.compile(
            r"`((?:get|list|save|show|undo|apply|delete|create|update)_[a-z_]+)`"
        )
        for where, text in texts.items():
            for name in sorted(set(named.findall(text))):
                with self.subTest(where=where, name=name):
                    self.assertTrue(
                        name in seen or name in taken,
                        f"{where} names `{name}`, which Claude's tool list doesn't have",
                    )

    def test_the_rules_say_what_a_missing_tool_means(self):
        """A chat keeps the tool list it started with, but `get_career` hands over today's
        rules: a tool added since is named and missing. Claude has to say why, not guess."""
        from jac.skill import RULES_DIR

        rules = " ".join((RULES_DIR / "applications.md").read_text().split())
        self.assertIn("started before jac added it", rules)
        self.assertIn("new chat", rules)

    def test_the_rules_speak_of_the_connector_alone(self):
        from jac.skill import RULES_DIR

        text = "".join(path.read_text() for path in sorted(RULES_DIR.glob("*.md")))
        for gone in (
            "scripts/jac.py",
            "file mode",
            "File mode",
            "JAC_TOKEN",
            "career file",
        ):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, text)


class McpAuthTests(_McpCase):
    """The connector is the token's: in the Authorization header, or as the URL's last
    segment for a connector dialog without request headers. Never the session."""

    def test_no_credentials_is_a_401_that_names_bearer(self):
        self.client.credentials()
        r = self._rpc("ping")
        self.assertEqual(r.status_code, 401)
        self.assertIn("Bearer", r["WWW-Authenticate"])

    def test_a_revoked_token_is_a_401(self):
        self.token.delete()
        self.assertEqual(self._rpc("ping").status_code, 401)

    def test_the_key_in_the_url(self):
        self.client.credentials()
        r = self._rpc("ping", url=f"{MCP_URL}{self.key}/")
        self.assertEqual(r.status_code, 200, r.content)
        self.token.refresh_from_db()
        self.assertIsNotNone(self.token.last_used_at)

    def test_a_wrong_key_in_the_url_is_a_401(self):
        self.client.credentials()
        r = self._rpc("ping", url=f"{MCP_URL}jac_not-a-real-key/")
        self.assertEqual(r.status_code, 401)

    def test_the_session_does_not_open_it(self):
        self.client.credentials()
        self.client.force_login(self.user)
        self.assertIn(self._rpc("ping").status_code, (401, 403))

    def test_a_token_still_opens_nothing_else(self):
        self.client.credentials()
        for url in (APPS_URL, "/api/llm/configs/"):
            with self.subTest(url=url):
                r = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {self.key}")
                self.assertIn(r.status_code, (401, 403))


class ConnectorPersonalityTests(_McpCase):
    """The personality through the connector: the anecdotes and the dossier Claude reads and
    writes, and what a letter gets from them."""

    def setUp(self):
        super().setUp()
        self.vibe = Anecdote.objects.create(
            user=self.user,
            title="Grandmother",
            story="I cared for my grandmother until she passed.",
            shows="Caring, family comes first.",
        )
        self.story = Anecdote.objects.create(
            user=self.user,
            title="West Highland Way",
            story="I walked the West Highland Way alone.",
            shows="Seeks out hard things, keeps going.",
            use=Anecdote.Use.story,
            fits_when="A Scottish employer; outdoor or tourism.",
        )
        self.theirs = Anecdote.objects.create(user=self.other, title="x", story="x")
        PersonalityProfile.objects.filter(user=self.user).update(
            dossier="Warm, steady, curious."
        )

    def test_get_career_carries_the_dossier_and_only_the_stories_to_tell(self):
        """Without the stories themselves: a letter writer that has one in front of it every
        time tells it too often (2026-11-29). Claude reads it with `get_personality` after the
        user's yes."""
        career = self._career()
        self.assertEqual(career["personality"], "Warm, steady, curious.")
        self.assertEqual(
            career["anecdotes"],
            [
                {
                    "id": f"anecdote:{self.story.pk}",
                    "title": "West Highland Way",
                    "shows": "Seeks out hard things, keeps going.",
                    "fits_when": "A Scottish employer; outdoor or tourism.",
                }
            ],
        )
        self.assertNotIn("walked the West Highland Way", json.dumps(career))
        self.assertNotIn("grandmother", json.dumps(career))  # a vibe story stays home

    def test_get_career_rules_keep_stories_rare(self):
        """2026-12-03: a story opening read like a blog post. The draft tells none; Claude
        suggests one after it, with the reason, and tells it on the user's yes."""
        data, _ = self._call("get_career")
        rules = " ".join(data["rules"].split())  # however the lines wrap
        self.assertIn("**Stories, rarely.**", rules)
        self.assertIn("the first draft tells none unless the user asked for it", rules)
        self.assertIn(
            "say so in a line after the draft, with the reason, and ask", rules
        )
        self.assertIn("clearly matches this posting", rules)
        self.assertIn('"Tell us about a time when you', rules)
        self.assertIn("something you know about the user that fits as clearly", rules)
        self.assertIn("At most one per letter", rules)
        self.assertIn("read its `story` with `get_personality`", rules)
        self.assertIn("offer to save it as an anecdote", rules)
        self.assertNotIn("next to an opening from the career", rules)

    def test_saving_the_personality_then_an_anecdote_keeps_it_current(self):
        """2026-11-29: the personality and an anecdote saved in one go, the anecdote a second
        later. Its `shows` line didn't change, so the personality still says it all."""
        self._call("save_personality", {"dossier": "Caring, gritty."})
        self._call(
            "save_anecdote",
            {"id": f"anecdote:{self.story.pk}", "fits_when": "A Scottish employer."},
        )
        data, _ = self._call("get_personality")
        self.assertFalse(data["personality"]["dossier_stale"])
        self._call(
            "save_anecdote",
            {"id": f"anecdote:{self.story.pk}", "shows": "Keeps going alone."},
        )
        data, _ = self._call("get_personality")
        self.assertTrue(data["personality"]["dossier_stale"])

    def test_get_personality_rules_after_the_first_live_test(self):
        """What the first real interview (2026-11-29) found missing or contradictory."""
        data, _ = self._call("get_personality")
        rules = " ".join(data["rules"].split())
        for said in (
            "in the language the user talks to you in",
            "**Ask for moments, one question at a time.**",
            "ask for the moment behind it",
            "**One moment per anecdote.**",
            "**The stranger test:**",
            "keep them apart",
            "volunteering, charity, politics and religion",
            "## Notes on how they work",
            "**Save the anecdotes first and the personality last,**",
            "typed rather than dictated",
            "**One style, not variants.**",
        ):
            with self.subTest(said=said):
                self.assertIn(said, rules)
        self.assertNotIn("religion, politics", rules)  # no longer always vibe

    def test_get_career_rules_tell_a_story_only_where_it_fits(self):
        data, _ = self._call("get_career")
        self.assertIn("`fits_when`", data["rules"])
        self.assertIn("`get_personality`", data["rules"])
        self.assertIn("`writing_style`", data["rules"])

    def test_get_career_carries_the_writing_style_and_no_sample(self):
        PersonalityProfile.objects.filter(user=self.user).update(
            style_dossier="Short sentences, no filler."
        )
        career = self._career()
        self.assertEqual(career["writing_style"], "Short sentences, no filler.")
        self.assertNotIn("writing_sample", career)
        data, _ = self._call("get_personality")
        self.assertEqual(data["personality"]["style"], "Short sentences, no filler.")

    def test_get_personality_shows_every_anecdote_and_the_rules(self):
        data, is_error = self._call("get_personality")
        self.assertFalse(is_error, data)
        self.assertIn("vibe", data["rules"])
        personality = data["personality"]
        self.assertEqual(personality["dossier"], "Warm, steady, curious.")
        self.assertEqual(
            [a["id"] for a in personality["anecdotes"]],
            [f"anecdote:{self.vibe.pk}", f"anecdote:{self.story.pk}"],
        )
        first = personality["anecdotes"][0]
        self.assertEqual(first["use"], "vibe")
        self.assertEqual(first["story"], "I cared for my grandmother until she passed.")
        self.assertIn("updated_at", first)
        self.assertIn("dossier_stale", personality)
        self.assertTrue(personality["url"].endswith("/account/personality"))

    def test_save_anecdote_creates_one(self):
        data, is_error = self._call(
            "save_anecdote",
            {
                "title": "Soup kitchen",
                "story": "Saturdays at the soup kitchen.",
                "shows": "Shows up, works with others.",
            },
        )
        self.assertFalse(is_error, data)
        self.assertIsNone(data["before"])
        a = Anecdote.objects.get(user=self.user, title="Soup kitchen")
        self.assertEqual(data["id"], f"anecdote:{a.pk}")
        self.assertEqual(a.use, Anecdote.Use.vibe)

    def test_save_anecdote_changes_only_what_it_sends_and_answers_with_before(self):
        for ref in (f"anecdote:{self.vibe.pk}", self.vibe.pk):
            with self.subTest(ref=ref):
                data, is_error = self._call(
                    "save_anecdote", {"id": ref, "shows": "Caring."}
                )
                self.assertFalse(is_error, data)
                self.vibe.refresh_from_db()
                self.assertEqual(self.vibe.shows, "Caring.")
                self.assertEqual(self.vibe.title, "Grandmother")
                self.assertEqual(data["before"]["id"], f"anecdote:{self.vibe.pk}")

    def test_save_anecdote_refuses_a_story_without_fits_when(self):
        data, is_error = self._call(
            "save_anecdote", {"id": f"anecdote:{self.vibe.pk}", "use": "story"}
        )
        self.assertTrue(is_error)
        self.assertIn("fits_when", data["errors"])

    def test_save_anecdote_deletes_one_and_answers_with_before(self):
        data, is_error = self._call(
            "save_anecdote", {"id": f"anecdote:{self.vibe.pk}", "delete": True}
        )
        self.assertFalse(is_error, data)
        self.assertEqual(data["before"]["title"], "Grandmother")
        self.assertFalse(Anecdote.objects.filter(pk=self.vibe.pk).exists())
        data, is_error = self._call(
            "save_anecdote",
            {"id": f"anecdote:{self.story.pk}", "delete": True, "title": "x"},
        )
        self.assertTrue(is_error)
        self.assertTrue(Anecdote.objects.filter(pk=self.story.pk).exists())

    def test_save_anecdote_refuses_someone_elses(self):
        for ref in (f"anecdote:{self.theirs.pk}", "anecdote:999999", "job:1", "seven"):
            with self.subTest(ref=ref):
                data, is_error = self._call("save_anecdote", {"id": ref, "title": "x"})
                self.assertTrue(is_error)
                self.assertIn("detail", data)
        self.theirs.refresh_from_db()
        self.assertEqual(self.theirs.title, "x")

    def test_save_personality_writes_the_dossier_and_answers_with_before(self):
        data, is_error = self._call(
            "save_personality", {"dossier": "Calm under pressure."}
        )
        self.assertFalse(is_error, data)
        self.assertEqual(
            data["before"], {"dossier": "Warm, steady, curious.", "style": ""}
        )
        prof = PersonalityProfile.objects.get(user=self.user)
        self.assertEqual(prof.dossier, "Calm under pressure.")
        self.assertIsNotNone(prof.dossier_updated_at)

    def test_save_personality_writes_the_style_alone(self):
        data, is_error = self._call("save_personality", {"style": "Short sentences."})
        self.assertFalse(is_error, data)
        prof = PersonalityProfile.objects.get(user=self.user)
        self.assertEqual(prof.style_dossier, "Short sentences.")
        self.assertIsNotNone(prof.style_updated_at)
        self.assertEqual(prof.dossier, "Warm, steady, curious.")  # untouched

    def test_save_personality_refuses_nothing_and_too_much(self):
        data, is_error = self._call("save_personality", {})
        self.assertTrue(is_error)
        data, is_error = self._call("save_personality", {"dossier": "x" * 5000})
        self.assertTrue(is_error)
        self.assertIn("dossier", data["errors"])


class McpToolTests(_McpCase):
    def _seen(self, obj):
        obj.refresh_from_db()
        return obj.updated_at.isoformat()

    def test_get_career_hands_over_the_rules_with_the_career(self):
        data, is_error = self._call("get_career")
        self.assertFalse(is_error)
        self.assertIn("Picking the CV entries", data["rules"])
        self.assertFalse(data["rules"].startswith("---"), "the frontmatter stays out")
        ids = [e["id"] for e in data["career"]["entries"]["jobs"]]
        self.assertEqual(ids, [f"job:{self.job.pk}"])
        self.assertEqual(
            data["career"]["highest_degree"], f"education:{self.master.pk}"
        )

    def test_get_career_carries_the_style_rules(self):
        self.user.personality.style_rules = (
            "No exclamation marks.\nNever say passionate."
        )
        self.user.personality.save()
        data, _ = self._call("get_career")
        self.assertEqual(
            data["career"]["letter_defaults"]["style_rules"],
            ["No exclamation marks.", "Never say passionate."],
        )
        self.assertIn("letter_defaults.style_rules", data["rules"])

    def test_get_career_names_the_checks_jac_runs(self):
        data, _ = self._call("get_career")
        self.assertEqual(
            data["career"]["letter_defaults"]["style_checks"],
            ["no_dashes", "no_antithesis", "candidate_first", "no_fit_claims"],
        )
        self.user.personality.style_no_dashes = False
        self.user.personality.style_candidate_first = False
        self.user.personality.save()
        data, _ = self._call("get_career")
        self.assertEqual(
            data["career"]["letter_defaults"]["style_checks"],
            ["no_antithesis", "no_fit_claims"],
        )

    def test_get_career_rules_open_the_letter_with_motivation_and_a_profile(self):
        data, _ = self._call("get_career")
        rules = " ".join(data["rules"].split())  # however the lines wrap
        self.assertIn(
            "**Open with the candidate's motivation and a short profile.**", rules
        )
        self.assertIn("not a blog post", rules)
        self.assertIn(
            "It comes from `personality` and what you know about the user", rules
        )
        self.assertIn("ask instead of making one up", rules)
        self.assertIn("two or three things they have done", rules)
        self.assertIn("The shape, not the words (never reuse this example)", rules)
        self.assertIn('Starting with "ich" is not enough', rules)
        self.assertIn("never open by", rules)
        self.assertIn("**Let the evidence speak.**", rules)

    def test_get_career_rules_say_whose_word_counts(self):
        """The user's word, then their style rules (broken only after their yes), then jac's
        letter rules (Claude knows the user better: it departs with a reason it names)."""
        data, _ = self._call("get_career")
        rules = " ".join(data["rules"].split())
        self.assertIn("**Whose word counts.** Three things never bend", rules)
        self.assertIn("**The user's word:**", rules)
        self.assertIn(
            "suggest that in a line after the draft and wait for the yes", rules
        )
        self.assertIn("name the rule and the reason in a line after the draft", rules)
        self.assertIn("A warning jac gives for a rule broken on purpose stands", rules)
        self.assertIn('unless the user says otherwise (see "Whose word counts")', rules)

    def test_get_career_rules_put_a_fact_into_the_career_before_the_letter(self):
        """Claude knows things jac doesn't: a fact about the candidate reaches a letter once it's
        in the career, after the user's yes."""
        data, _ = self._call("get_career")
        rules = " ".join(data["rules"].split())
        self.assertIn("ask whether to add it to the career first", rules)
        self.assertIn("use it once it's there", rules)

    def test_get_career_review_hands_over_its_rules(self):
        data, is_error = self._call("get_career_review")
        self.assertFalse(is_error)
        self.assertIn("Rules for changes", data["rules"])
        self.assertIn("findings", data["review"])

    def test_save_application_warns_about_broken_style_rules(self):
        body = (
            "Ich bringe Erfahrung mit — und Neugier. "
            "Ich schreibe nicht nur Code, sondern auch Tests. " + _letter(180)
        )
        payload = self._payload(
            letter={"body": body, "tone": "formal", "closing": "Beste Grüße – Alice"}
        )
        data, is_error = self._call("save_application", payload)
        self.assertFalse(is_error, data)
        style = [w for w in data["warnings"] if "rule (" in w]
        self.assertEqual(len(style), 3, data["warnings"])
        body_dash, body_antithesis, closing_dash = style
        self.assertIn("no_dashes", body_dash)
        self.assertIn("Erfahrung mit — und Neugier.", body_dash)
        self.assertIn("no_antithesis", body_antithesis)
        self.assertIn("nicht nur Code, sondern auch Tests", body_antithesis)
        self.assertIn("The closing", closing_dash)

    def test_save_application_warns_about_a_mirrored_opening(self):
        body = "Sie suchen eine Entwicklerin, die anpackt. " + _letter(180)
        payload = self._payload(
            letter={"body": body, "tone": "formal", "closing": "Ihr Alice Muster"}
        )
        data, is_error = self._call("save_application", payload)
        self.assertFalse(is_error, data)
        (opening,) = [w for w in data["warnings"] if "candidate_first" in w]
        self.assertIn("The body", opening)
        self.assertIn('"Sie suchen eine Entwicklerin, die anpackt."', opening)

    def test_save_application_warns_about_a_fit_claim(self):
        body = _letter(180) + ". Genau diese Mischung beschreibt Ihre Stelle."
        payload = self._payload(letter={"body": body, "tone": "formal"})
        data, is_error = self._call("save_application", payload)
        self.assertFalse(is_error, data)
        (fit,) = [w for w in data["warnings"] if "no_fit_claims" in w]
        self.assertIn("The body", fit)
        self.assertIn('"Genau diese Mischung beschreibt Ihre Stelle."', fit)

    def test_save_application_refusals_come_back_as_tool_errors(self):
        for args in (
            {**self._payload(), "posting": {"title": "no text"}},
            {**self._payload(), "entries": [f"skill:{self.theirs.pk}"]},
            {"id": 999999, "letter": {"body": "x"}},
            {"id": "seven"},
        ):
            with self.subTest(args=args):
                data, is_error = self._call("save_application", args)
                self.assertTrue(is_error, data)
        self.assertFalse(JobApplication.objects.filter(user=self.user).exists())

    def test_someone_elses_application_is_not_found(self):
        theirs = make_application(self.other)
        for name, args in (
            ("get_application", {"id": theirs.pk}),
            ("save_application", {"id": theirs.pk, "notes": "mine now"}),
        ):
            with self.subTest(tool=name):
                _, is_error = self._call(name, args)
                self.assertTrue(is_error)
        theirs.refresh_from_db()
        self.assertNotEqual(theirs.notes, "mine now")

    def test_apply_check_apply_list_and_undo_career_changes(self):
        change = {
            "id": f"job:{self.job.pk}",
            "seen": self._seen(self.job),
            "why": "Says what was built.",
            "set": {"description": "- Built the billing API"},
        }
        checked, is_error = self._call(
            "apply_career_changes", {"changes": [change], "dry_run": True}
        )
        self.assertFalse(is_error, checked)
        self.job.refresh_from_db()
        self.assertEqual(self.job.description, "")

        applied, is_error = self._call("apply_career_changes", {"changes": [change]})
        self.assertFalse(is_error, applied)
        self.job.refresh_from_db()
        self.assertEqual(self.job.description, "- Built the billing API")
        batch = CareerChange.objects.get(pk=applied["id"])
        self.assertEqual(batch.source, CareerChange.Source.claude)

        listed, _ = self._call("list_career_changes")
        self.assertEqual([b["id"] for b in listed], [batch.pk])

        undone, is_error = self._call("undo_career_changes", {"id": batch.pk})
        self.assertFalse(is_error, undone)
        self.job.refresh_from_db()
        self.assertEqual(self.job.description, "")

    def test_undo_of_someone_elses_batch_is_not_found(self):
        theirs = CareerChange.objects.create(user=self.other, changes=[], stamps={})
        _, is_error = self._call("undo_career_changes", {"id": theirs.pk})
        self.assertTrue(is_error)


# ── Coach links ─────────────────────────────────────────────────────────────────────────────────
COACH_URL = "/api/jac/coach/"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
COACH_TWICE_AN_HOUR = {
    **dj_settings.REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": {"coach": "2/hour"},
}


def _coach_application(
    user,
    title,
    company,
    *,
    status="draft",
    sent_at=None,
    outcome="",
    delivery="",
    letter="",
    salary="",
    fit=None,
    notes="",
):
    posting = JobPosting.objects.create(
        user=user,
        title=title,
        posting_text=f"POSTING-TEXT of {title}",
        source_url=f"https://jobs.example.com/{title.replace(' ', '-').lower()}",
    )
    JobPostAddress.objects.create(
        job_posting=posting,
        company=company,
        street="Hauptstraße 1",
        zip="10115",
        city="Berlin",
    )
    return JobApplication.objects.create(
        user=user,
        posting=posting,
        status=status,
        sent_at=sent_at,
        response_outcome=outcome,
        delivery_method=delivery,
        cover_letter=letter,
        salary_note=salary,
        fit=fit,
        notes=notes,
    )


def _xlsx_text(body: bytes) -> str:
    """A workbook's text cells and sheet names, as one string to search."""
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        return (
            z.read("xl/sharedStrings.xml").decode() + z.read("xl/workbook.xml").decode()
        )


class _CoachCase(APITestCase):
    """Alice: one application sent by email (late on 20 Nov, Berlin time 21 Nov), one that got a
    rejection, one draft, a job on her CV and an anecdote. Bob: one sent application."""

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user()
        User.objects.filter(pk=cls.user.pk).update(
            email="alice@example.com", first_name="Alice", last_name="Example"
        )
        cls.user.refresh_from_db()
        cls.other = make_user("bob")
        cls.sent = _coach_application(
            cls.user,
            "Backend Engineer",
            "Acme GmbH",
            status="sent",
            sent_at=datetime(2026, 11, 20, 23, 30, tzinfo=UTC),
            delivery="email",
            letter="SENT-LETTER",
            salary="SALARY-NOTE",
            fit=4,
            notes="PRIVATE-NOTE",
        )
        cls.answered = _coach_application(
            cls.user,
            "Data Engineer",
            "Beta AG",
            status="response",
            sent_at=datetime(2026, 11, 25, 9, 0, tzinfo=UTC),
            outcome="rejected",
            delivery="manual",
        )
        cls.draft = _coach_application(cls.user, "Draft Role", "Gamma GmbH")
        cls.theirs = _coach_application(
            cls.other,
            "Their Role",
            "Other Corp",
            status="sent",
            sent_at=datetime(2026, 11, 22, 9, 0, tzinfo=UTC),
        )
        Job.objects.create(
            user=cls.user,
            title="Developer",
            company="Delta GmbH",
            started=date(2020, 1, 1),
            description="Built things",
        )
        Anecdote.objects.create(
            user=cls.user, title="ANECDOTE-TITLE", story="ANECDOTE-STORY"
        )

    def setUp(self):
        cache.clear()  # the coach throttle's history lives in the default cache
        self.addCleanup(cache.clear)

    def _get(self, key, path="view/", **params):
        """The coach's request: a bare client, the key in the header, no session."""
        return APIClient().get(
            f"{COACH_URL}{path}", params, HTTP_AUTHORIZATION=f"Bearer {key}"
        )


class CoachLinkManagementTests(_CoachCase):
    """Account → Career coach: the user mints a link, picks what it shows and revokes it, on the
    session only."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def _create(self, **body):
        return self.client.post(f"{COACH_URL}links/", body, format="json")

    def test_the_key_is_shown_once_and_only_its_hash_is_kept(self):
        r = self._create(name="Agentur für Arbeit")
        self.assertEqual(r.status_code, 201, r.data)
        key = r.data["key"]
        self.assertTrue(key.startswith("coach_"), key)
        link = CoachLink.objects.get(pk=r.data["id"])
        self.assertEqual(len(link.key_hash), 64)
        self.assertNotIn(key, (link.key_hash, link.prefix))
        listed = self.client.get(f"{COACH_URL}links/").data["results"]
        self.assertEqual(listed[0]["name"], "Agentur für Arbeit")
        self.assertNotIn("key", listed[0])

    def test_a_new_link_shows_the_sent_applications_and_the_cv(self):
        self.assertEqual(self._create(name="x").data["scopes"], ["sent", "career"])

    def test_the_pick_is_the_users(self):
        r = self._create(name="x", scopes=["sent", "drafts", "fit", "sent"])
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(sorted(r.data["scopes"]), ["drafts", "fit", "sent"])

    def test_an_unknown_or_empty_pick_is_refused(self):
        """Nothing outside the list can be ticked: notes and anecdotes aren't on it."""
        for scopes in (["sent", "anecdotes"], ["notes"], []):
            with self.subTest(scopes=scopes):
                r = self._create(name="x", scopes=scopes)
                self.assertEqual(r.status_code, 400)
                self.assertIn("scopes", r.data)
        self.assertFalse(CoachLink.objects.exists())

    def test_at_most_five_links(self):
        for i in range(CoachLink.MAX_PER_USER):
            self.assertEqual(self._create(name=f"link {i}").status_code, 201)
        self.assertEqual(self._create(name="one more").status_code, 400)

    def test_the_pick_can_change_later(self):
        link, key = mint_coach_link(self.user, "x")
        r = self.client.patch(
            f"{COACH_URL}links/{link.pk}/", {"scopes": ["drafts"]}, format="json"
        )
        self.assertEqual(r.status_code, 200, r.data)
        data = self._get(key).data
        self.assertIn("drafts", data)
        self.assertNotIn("sent", data)
        self.assertNotIn("career", data)

    def test_revoking_stops_the_link(self):
        link, key = mint_coach_link(self.user, "x")
        r = self.client.delete(f"{COACH_URL}links/{link.pk}/")
        self.assertEqual(r.status_code, 204)
        self.assertEqual(self._get(key).status_code, 401)

    def test_someone_elses_link_is_not_found(self):
        theirs, _ = mint_coach_link(self.other, "x")
        r = self.client.patch(
            f"{COACH_URL}links/{theirs.pk}/", {"scopes": ["salary"]}, format="json"
        )
        self.assertEqual(r.status_code, 404)
        self.assertEqual(
            self.client.delete(f"{COACH_URL}links/{theirs.pk}/").status_code, 404
        )
        theirs.refresh_from_db()
        self.assertEqual(theirs.scopes, ["sent", "career"])

    def test_the_list_shows_the_last_openings(self):
        _, key = mint_coach_link(self.user, "x")
        self._get(key)
        self._get(key, "view/export/")
        row = self.client.get(f"{COACH_URL}links/").data["results"][0]
        self.assertEqual([v["kind"] for v in row["visits"]], ["export", "view"])
        self.assertIsNotNone(row["last_used_at"])

    def test_a_coach_key_manages_nothing(self):
        """Links live on the session: a coach key can't list them, mint one or widen its own."""
        link, key = mint_coach_link(self.user, "x")
        coach = APIClient()
        auth = {"HTTP_AUTHORIZATION": f"Bearer {key}"}
        self.assertIn(coach.get(f"{COACH_URL}links/", **auth).status_code, (401, 403))
        self.assertIn(
            coach.post(
                f"{COACH_URL}links/", {"name": "more"}, format="json", **auth
            ).status_code,
            (401, 403),
        )
        self.assertIn(
            coach.patch(
                f"{COACH_URL}links/{link.pk}/",
                {"scopes": ["salary"]},
                format="json",
                **auth,
            ).status_code,
            (401, 403),
        )
        link.refresh_from_db()
        self.assertEqual(link.scopes, ["sent", "career"])
        self.assertEqual(CoachLink.objects.count(), 1)


class CoachViewTests(_CoachCase):
    """What a coach link shows: only what its pick names, and never as the user."""

    def test_no_key_or_an_unknown_one_is_refused(self):
        self.assertEqual(APIClient().get(f"{COACH_URL}view/").status_code, 401)
        for key in ("coach_nope", "jac_nope", "nope"):
            with self.subTest(key=key):
                self.assertEqual(self._get(key).status_code, 401)

    def test_an_inactive_owner_shows_nothing(self):
        _, key = mint_coach_link(self.user, "x")
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertEqual(self._get(key).status_code, 401)

    def test_a_new_link_lists_the_sent_applications_and_the_cv(self):
        _, key = mint_coach_link(self.user, "x")
        r = self._get(key)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["owner"]["name"], "Alice Example")
        self.assertEqual(r.data["scopes"], ["sent", "career"])
        # Newest sent first, and only Alice's.
        self.assertEqual(
            [a["title"] for a in r.data["sent"]], ["Data Engineer", "Backend Engineer"]
        )
        row = r.data["sent"][1]
        self.assertEqual(row["company"], "Acme GmbH")
        self.assertEqual(row["address"], "Hauptstraße 1, 10115 Berlin")
        self.assertEqual(
            row["posting_url"], "https://jobs.example.com/backend-engineer"
        )
        self.assertEqual(row["delivery"], "email")
        self.assertEqual(row["state"], "sent")
        for absent in ("letter", "salary_note", "fit"):
            self.assertNotIn(absent, row)
        for absent in ("drafts", "responses"):
            self.assertNotIn(absent, r.data)
        self.assertEqual(r.data["career"]["jobs"][0]["company"], "Delta GmbH")

    def test_the_date_is_the_owners_day(self):
        """Sent at 23:30 UTC on 20 November is 21 November in Berlin, where the Agentur reads it."""
        _, key = mint_coach_link(self.user, "x")
        row = self._get(key).data["sent"][1]
        self.assertEqual(row["sent_on"], "2026-11-21")

    def test_responses_are_counts_only(self):
        """No row says which employer answered, or how: the state of an answered one is "sent"."""
        _, key = mint_coach_link(self.user, "x", scopes=["sent", "responses"])
        data = self._get(key).data
        self.assertEqual(
            data["responses"],
            {
                "total": 1,
                "interview": 0,
                "offer": 0,
                "rejected": 1,
                "other": 0,
                "waiting": 1,
            },
        )
        self.assertEqual({a["state"] for a in data["sent"]}, {"sent"})
        self.assertNotIn("rejected", json.dumps(data["sent"]))

    def test_without_the_pick_an_answered_application_still_reads_as_sent(self):
        _, key = mint_coach_link(self.user, "x")
        data = self._get(key).data
        self.assertEqual({a["state"] for a in data["sent"]}, {"sent"})
        self.assertNotIn("rejected", json.dumps(data))

    def test_drafts_are_their_own_pick(self):
        _, key = mint_coach_link(self.user, "x", scopes=["drafts"])
        data = self._get(key).data
        self.assertEqual([a["title"] for a in data["drafts"]], ["Draft Role"])
        self.assertEqual(data["drafts"][0]["state"], "draft")
        self.assertIsNone(data["drafts"][0]["sent_on"])
        self.assertNotIn("sent", data)
        self.assertNotIn("career", data)

    def test_letters_salary_notes_and_fit_ratings_come_when_picked(self):
        _, key = mint_coach_link(
            self.user, "x", scopes=["sent", "letters", "salary", "fit"]
        )
        row = self._get(key).data["sent"][1]
        self.assertEqual(row["letter"], "SENT-LETTER")
        self.assertEqual(row["salary_note"], "SALARY-NOTE")
        self.assertEqual(row["fit"], 4)

    def test_never_notes_anecdotes_postings_or_anyone_elses(self):
        """Every pick at once still leaves out what no link may show."""
        _, key = mint_coach_link(self.user, "x", scopes=list(CoachLink.Scope.values))
        body = json.dumps(self._get(key).data, ensure_ascii=False)
        for secret in (
            "PRIVATE-NOTE",
            "ANECDOTE",
            "POSTING-TEXT",
            "Their Role",
            "Other Corp",
            "alice@example.com",
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, body)

    def test_the_coach_is_never_the_user(self):
        """The key opens the coach view and nothing else: not the app's API, not the preview,
        not the connector."""
        _, key = mint_coach_link(self.user, "x")
        coach = APIClient()
        auth = {"HTTP_AUTHORIZATION": f"Bearer {key}"}
        for path in (
            "/api/jac/applications/",
            "/api/jac/jobs/",
            "/api/jac/career/export/",
            f"{COACH_URL}preview/",
        ):
            with self.subTest(path=path):
                self.assertIn(coach.get(path, **auth).status_code, (401, 403))
        r = coach.post(
            MCP_URL,
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r.status_code, 401)

    def test_a_connector_token_opens_no_coach_view(self):
        _, key = mint_token(self.user, "laptop")
        self.assertEqual(self._get(key).status_code, 401)

    def test_an_opening_is_recorded_and_mailed_at_most_once_an_hour(self):
        link, key = mint_coach_link(self.user, "Agentur für Arbeit")
        self._get(key)
        self._get(key, "view/export/")
        self.assertEqual(
            list(link.visits.values_list("kind", flat=True)), ["export", "view"]
        )
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["alice@example.com"])
        self.assertIn("Agentur für Arbeit", message.subject)
        self.assertIn("/account/coach", message.body)
        self.assertNotIn(key, message.body)
        CoachLink.objects.filter(pk=link.pk).update(
            last_notified_at=timezone.now() - timedelta(hours=2)
        )
        self._get(key)
        self.assertEqual(len(mail.outbox), 2)

    def test_only_the_last_fifty_openings_are_kept(self):
        link, key = mint_coach_link(self.user, "x")
        CoachVisit.objects.bulk_create(
            [CoachVisit(link=link, kind="view") for _ in range(CoachVisit.KEEP + 5)]
        )
        self._get(key)
        self.assertEqual(link.visits.count(), CoachVisit.KEEP)

    @override_settings(REST_FRAMEWORK=COACH_TWICE_AN_HOUR)
    def test_a_link_is_throttled(self):
        _, key = mint_coach_link(self.user, "x")
        self.assertEqual(self._get(key).status_code, 200)
        self.assertEqual(self._get(key).status_code, 200)
        self.assertEqual(self._get(key).status_code, 429)

    def test_the_owners_preview_records_and_mails_nothing(self):
        self.client.force_login(self.user)
        r = self.client.get(f"{COACH_URL}preview/", {"scopes": "sent,drafts"})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual([a["title"] for a in r.data["drafts"]], ["Draft Role"])
        self.assertNotIn("career", r.data)
        r = self.client.get(f"{COACH_URL}preview/export/", {"scopes": "sent"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(CoachVisit.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_the_preview_refuses_an_unknown_pick_and_a_stranger(self):
        self.client.force_login(self.user)
        r = self.client.get(f"{COACH_URL}preview/", {"scopes": "sent,notes"})
        self.assertEqual(r.status_code, 400)
        self.client.logout()
        r = self.client.get(f"{COACH_URL}preview/", {"scopes": "sent"})
        self.assertEqual(r.status_code, 403)


class CoachExportTests(_CoachCase):
    """The Excel file: one sheet per pick, in the page's language, built from what the page
    shows."""

    def test_the_coach_downloads_a_workbook_in_german(self):
        _, key = mint_coach_link(self.user, "x")
        r = self._get(key, "view/export/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], XLSX)
        self.assertIn("attachment", r["Content-Disposition"])
        text = _xlsx_text(r.content)
        for expected in (
            "Bewerbungen",
            "Lebenslauf",
            "Arbeitgeber",
            "Art der Bewerbung",
            "Backend Engineer",
            "Acme GmbH",
            "E-Mail",
            "Delta GmbH",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, text)
        for absent in ("Draft Role", "SALARY-NOTE", "SENT-LETTER", "PRIVATE-NOTE"):
            with self.subTest(absent=absent):
                self.assertNotIn(absent, text)

    def test_english_on_request(self):
        _, key = mint_coach_link(self.user, "x")
        r = self._get(key, "view/export/", lang="en")
        text = _xlsx_text(r.content)
        for expected in ("Applications", "CV", "Employer", "Applied via"):
            with self.subTest(expected=expected):
                self.assertIn(expected, text)
        self.assertNotIn("Arbeitgeber", text)

    def test_every_pick_has_its_place(self):
        _, key = mint_coach_link(self.user, "x", scopes=list(CoachLink.Scope.values))
        text = _xlsx_text(self._get(key, "view/export/").content)
        for expected in (
            "Entwürfe",
            "Draft Role",
            "Antworten",
            "Absage",
            "Anschreiben",
            "SENT-LETTER",
            "Gehaltsnotiz",
            "SALARY-NOTE",
            "Passung",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, text)
        for absent in ("PRIVATE-NOTE", "ANECDOTE", "POSTING-TEXT", "Their Role"):
            with self.subTest(absent=absent):
                self.assertNotIn(absent, text)

    def test_the_owner_downloads_their_own_pick(self):
        self.client.force_login(self.user)
        r = self.client.get(
            f"{COACH_URL}preview/export/", {"scopes": "sent,salary", "lang": "en"}
        )
        self.assertEqual(r.status_code, 200)
        text = _xlsx_text(r.content)
        self.assertIn("SALARY-NOTE", text)
        self.assertIn("Salary note", text)
        self.assertNotIn("Delta GmbH", text)
