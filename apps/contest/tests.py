"""Дедлайны — самое дорогое место: ошибка здесь ломает олимпиаду."""

import tempfile
from datetime import timedelta
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.testing import make_eligible
from apps.contest.models import Grade, Problem, ProblemAttachment, Score, Submission, SubmissionFile
from apps.seasons.models import Season, Stage


def open_problem(max_score=Decimal(10), author=None):
    """Задача этапа, который идёт прямо сейчас.

    Демо-данные задач дистанционного тура не содержат (их заводят
    организаторы), поэтому тесты, которым нужна открытая задача,
    заводят её сами.
    """
    now = timezone.now()
    season = Season.objects.get(year=2027)
    stage, _ = Stage.objects.get_or_create(
        season=season, slug="open-now",
        defaults={"kind": Stage.Kind.ONLINE, "title": "Идущий этап", "order": 50,
                  "starts_at": now - timedelta(days=1), "ends_at": now + timedelta(days=1),
                  "is_published": True},
    )
    number = stage.problems.count() + 1
    return Problem.objects.create(stage=stage, number=number, title=f"Задача {number}",
                                  max_score=max_score, created_by=author,
                                  status=Problem.Status.APPROVED)


class DeadlineTest(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.season = Season.objects.create(year=2099, slug="s", title="S", is_active=True, is_published=True)
        self.user = User.objects.create_user("a@b.ru", "pass12345")

    def _problem(self, starts, ends):
        # Счётчик в slug: у этапа он уникален в пределах сезона, а один
        # тест заводит несколько этапов с одинаковыми датами.
        self._stage_no = getattr(self, "_stage_no", 0) + 1
        stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.ONLINE, slug=f"st{self._stage_no}",
            title="Этап", starts_at=starts, ends_at=ends, is_published=True,
        )
        return Problem.objects.create(stage=stage, number=1, title="Задача",
                                      max_score=Decimal(10), status=Problem.Status.APPROVED)

    def test_open_stage_accepts_submissions(self):
        p = self._problem(self.now - timedelta(days=1), self.now + timedelta(days=1))
        self.assertTrue(p.accepts_submissions)
        self.assertFalse(Submission.objects.create(user=self.user, problem=p).is_late)

    def test_closed_stage_rejects_submissions(self):
        p = self._problem(self.now - timedelta(days=2), self.now - timedelta(days=1))
        self.assertFalse(p.accepts_submissions)

    def test_submission_after_deadline_is_marked_late(self):
        p = self._problem(self.now - timedelta(days=2), self.now - timedelta(minutes=1))
        self.assertTrue(Submission.objects.create(user=self.user, problem=p).is_late)

    def test_new_submission_replaces_previous_as_latest(self):
        p = self._problem(self.now - timedelta(days=1), self.now + timedelta(days=1))
        first = Submission.objects.create(user=self.user, problem=p)
        second = Submission.objects.create(user=self.user, problem=p)
        first.refresh_from_db()
        self.assertFalse(first.is_latest)
        self.assertTrue(second.is_latest)

    def test_unapproved_problem_hidden(self):
        """Пока администратор не одобрил задачу, участники её не видят."""
        for status in (Problem.Status.DRAFT, Problem.Status.PENDING, Problem.Status.REJECTED):
            with self.subTest(status=status):
                p = self._problem(self.now - timedelta(days=1), self.now + timedelta(days=1))
                p.status = status
                p.save()
                self.assertNotIn(p, Problem.objects.visible())
                p.delete()

    def test_problem_hidden_until_stage_starts(self):
        """Время публикации общее для этапа — его начало."""
        p = self._problem(self.now + timedelta(hours=1), self.now + timedelta(days=1))
        self.assertNotIn(p, Problem.objects.visible())

    def test_offline_problem_hidden_from_participants_until_results_published(self):
        """Задачи очного этапа скрыты от участников до публикации результатов."""
        organizer = User.objects.create_user("org_off@b.ru", "pass12345", role=User.Role.ORGANIZER)
        participant = User.objects.create_user("part_off@b.ru", "pass12345", role=User.Role.PARTICIPANT, email_confirmed=True)

        stage_offline = Stage.objects.create(
            season=self.season,
            kind=Stage.Kind.OFFLINE,
            slug="offline-test-stage",
            title="Очный этап",
            starts_at=self.now - timedelta(days=1),
            ends_at=self.now + timedelta(days=1),
            is_published=True,
            results_published=False,
        )
        p = Problem.objects.create(
            stage=stage_offline,
            number="1.1",
            title="Задача очного тура 1.1",
            statement_html="<p>Секретное условие очного тура</p>",
            status=Problem.Status.APPROVED,
        )

        # 1. До публикации результатов задача исключена из visible()
        self.assertNotIn(p, Problem.objects.visible())
        self.assertFalse(p.can_be_viewed_by(participant))
        self.assertTrue(p.can_be_viewed_by(organizer))
        self.assertFalse(p.accepts_submissions)

        # 2. По прямой ссылке участник получает 404
        self.client.force_login(participant)
        resp = self.client.get(reverse("contest:problem_detail", args=[p.pk]))
        self.assertEqual(resp.status_code, 404)

        # 3. Организатор видит задачу по прямой ссылке
        self.client.force_login(organizer)
        resp = self.client.get(reverse("contest:problem_detail", args=[p.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Секретное условие очного тура")

        # 4. Администратор публикует результаты очного этапа
        stage_offline.results_published = True
        stage_offline.save()

        # 5. Теперь задача видна в visible() и участник может её открыть по ссылке
        self.assertIn(p, Problem.objects.visible())
        self.assertTrue(p.can_be_viewed_by(participant))

        self.client.force_login(participant)
        resp = self.client.get(reverse("contest:problem_detail", args=[p.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Секретное условие очного тура")


class ReviewAccessTest(TestCase):
    """Проверять решения может организатор — прямо на сайте, без админки."""

    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)

    def setUp(self):
        self.participant = User.objects.create_user("kid2@e.ru", "olymp12345")
        self.organizer = User.objects.create_user("org2@e.ru", "olymp12345",
                                                  role=User.Role.ORGANIZER)

    def test_anonymous_is_sent_to_login(self):
        response = self.client.get(reverse("contest:review_list"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])

    def test_participant_is_refused(self):
        self.client.force_login(self.participant)
        self.assertEqual(self.client.get(reverse("contest:review_list")).status_code, 403)

    def test_organizer_gets_in(self):
        self.client.force_login(self.organizer)
        self.assertEqual(self.client.get(reverse("contest:review_list")).status_code, 200)

    def test_tours_offer_their_own_tools_only(self):
        """Задачи живут на дистанционном туре, площадки — на очном.

        Смешивать их в одной панели незачем: это разные туры и разная
        работа, а лишние ссылки только мешают искать нужную.
        """
        self.client.force_login(self.organizer)

        online = self.client.get("/online/").content.decode()
        self.assertIn(reverse("contest:review_list"), online)
        self.assertIn(reverse("contest:problem_new"), online)
        self.assertNotIn(reverse("venues:apply"), online)

        offline = self.client.get("/offline/").content.decode()
        self.assertIn(reverse("venues:apply"), offline)
        self.assertNotIn(reverse("contest:problem_new"), offline)

    def test_participant_sees_no_organizer_panel(self):
        self.client.force_login(self.participant)
        html = self.client.get("/online/").content.decode()
        self.assertNotIn("organizer-bar", html)


class ReviewGradingTest(TestCase):
    """Оценка выставляется на той же странице, где видно файлы решения."""

    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)

    def setUp(self):
        self.organizer = User.objects.create_user("org3@e.ru", "olymp12345",
                                                  role=User.Role.ORGANIZER)
        self.kid = User.objects.create_user("kid3@e.ru", "olymp12345")
        # Задача с заданным максимумом: именно на ней проверяется верхняя
        # граница балла. У задач без максимума её нет — это отдельный тест.
        self.problem = open_problem()
        self.submission = Submission.objects.create(user=self.kid, problem=self.problem)
        self.client.force_login(self.organizer)

    def _grade(self, **extra):
        data = {"score": "7", "comment": "Не хватает оценки погрешности.",
                "status": Grade.Status.GRADED}
        return self.client.post(reverse("contest:review_detail", args=[self.submission.pk]),
                                data | extra)

    def test_grade_is_saved_with_its_reviewer(self):
        self._grade()
        grade = Grade.objects.get(submission=self.submission)
        self.assertEqual(grade.score, Decimal("7"))
        self.assertEqual(grade.reviewer, self.organizer)
        self.assertEqual(grade.status, Grade.Status.GRADED)

    def test_score_above_maximum_is_rejected(self):
        """Иначе опечатка «100» вместо «10» молча портит итоговую таблицу."""
        response = self._grade(score="1000")
        self.assertFormError(response.context["form"], "score",
                             f"Больше максимума за задачу ({self.problem.max_score:g}).")
        self.assertFalse(Grade.objects.filter(submission=self.submission).exists())

    def test_problem_without_a_maximum_accepts_any_score(self):
        """Максимум необязателен: шкалу можно уточнить уже при проверке."""
        free = open_problem(max_score=None)
        submission = Submission.objects.create(user=self.kid, problem=free)

        self.client.post(reverse("contest:review_detail", args=[submission.pk]),
                         {"score": "42", "comment": "", "status": Grade.Status.GRADED})
        self.assertEqual(Grade.objects.get(submission=submission).score, Decimal("42"))

    def test_negative_score_is_rejected(self):
        self._grade(score="-5")
        self.assertFalse(Grade.objects.filter(submission=self.submission).exists())

    def test_regrading_updates_instead_of_duplicating(self):
        self._grade()
        self._grade(score="9")
        self.assertEqual(Grade.objects.filter(submission=self.submission).count(), 1)
        self.assertEqual(Grade.objects.get(submission=self.submission).score, Decimal("9"))

    def test_queue_hides_checked_work_by_default(self):
        """Заходят сюда за непроверенным — оценённое не должно мешаться."""
        queue = f"{reverse('contest:review_list')}?problem={self.problem.pk}"
        link = reverse("contest:review_detail", args=[self.submission.pk])

        self.assertIn(link, self.client.get(queue).content.decode())

        self._grade()
        self.assertNotIn(link, self.client.get(queue).content.decode())
        # Но найти его можно, переключив фильтр.
        self.assertIn(link, self.client.get(f"{queue}&status=graded").content.decode())

    def test_score_is_hidden_until_results_are_published(self):
        """Пока ведомость заполняется, баллы участникам показывать нельзя."""
        self._grade()
        self.client.force_login(self.kid)
        html = self.client.get(reverse("contest:my_submissions")).content.decode()
        self.assertIn("скоро", html)

    def test_participant_sees_the_score_after_publication(self):
        self._grade()
        stage = self.problem.stage
        stage.results_published = True
        stage.save(update_fields=["results_published"])

        self.client.force_login(self.kid)
        html = self.client.get(reverse("contest:my_submissions")).content.decode()
        self.assertNotIn("скоро", html)
        self.assertIn("7", html)

    def test_scores_are_grouped_by_stage_with_separate_totals(self):
        from apps.contest.models import Problem, Score
        from apps.participation.models import Registration
        from apps.seasons.models import Season, Stage

        season = Season.objects.active()
        registration, _ = Registration.objects.get_or_create(user=self.kid, season=season)

        stage1 = self.problem.stage
        stage1.results_published = True
        stage1.order = 1
        stage1.save()

        stage2 = Stage.objects.create(
            season=season,
            slug="offline-round",
            title="Очный этап",
            kind=Stage.Kind.OFFLINE,
            order=1,
            starts_at=stage1.starts_at,
            ends_at=stage1.ends_at,
            results_published=True,
            is_published=True,
        )
        problem2 = Problem.objects.create(
            stage=stage2,
            number=1,
            title="Очная задача",
            status=Problem.Status.APPROVED,
        )

        Score.objects.create(
            registration=registration,
            problem=self.problem,
            points=Decimal("15"),
            entered_by=self.organizer,
        )
        Score.objects.create(
            registration=registration,
            problem=problem2,
            points=Decimal("40"),
            entered_by=self.organizer,
        )

        self.client.force_login(self.kid)
        resp = self.client.get(reverse("contest:my_submissions"))
        self.assertEqual(resp.status_code, 200)

        stage_results = resp.context["stage_results"]
        self.assertEqual(len(stage_results), 2)
        totals = {sr["stage"].title: sr["total"] for sr in stage_results}
        self.assertEqual(totals[stage1.title], Decimal("15"))
        self.assertEqual(totals[stage2.title], Decimal("40"))

        html = resp.content.decode()
        self.assertIn(stage1.title, html)
        self.assertIn(stage2.title, html)
        self.assertIn("15", html)
        self.assertIn("40", html)
        self.assertIn("В зачёт отбора идёт лучший результат", html)

    def test_skipped_offline_scores_hidden_from_my_submissions(self):
        """Пропущенные задачи другого комплекта не показываются на странице результатов."""
        from apps.participation.models import Registration

        now = timezone.now()
        season = self.problem.stage.season
        registration, _ = Registration.objects.get_or_create(season=season, user=self.kid)
        stage = Stage.objects.create(
            season=season,
            kind=Stage.Kind.OFFLINE,
            slug="offline-skip-test",
            title="Очный тур скип",
            starts_at=now - timedelta(days=2),
            ends_at=now + timedelta(days=2),
            results_published=True,
            is_published=True,
        )
        p1 = Problem.objects.create(
            stage=stage, number="1.1", title="Задача к1", status=Problem.Status.APPROVED
        )
        p2 = Problem.objects.create(
            stage=stage, number="2.1", title="Задача к2", status=Problem.Status.APPROVED
        )
        Score.objects.create(
            registration=registration, problem=p1, points=Decimal("10"), is_skipped=False
        )
        Score.objects.create(
            registration=registration, problem=p2, points=Decimal("0"), is_skipped=True
        )

        self.client.force_login(self.kid)
        resp = self.client.get(reverse("contest:my_submissions"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn("Задача к1", html)
        self.assertNotIn("Задача к2", html)



class ProblemApprovalTest(TestCase):
    """Задачу заводит организатор, показывает участникам — администратор."""

    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)

    def setUp(self):
        from apps.seasons.models import Stage

        self.organizer = User.objects.create_user("author@e.ru", "olymp12345",
                                                  role=User.Role.ORGANIZER)
        self.other = User.objects.create_user("other@e.ru", "olymp12345",
                                              role=User.Role.ORGANIZER)
        self.kid = User.objects.create_user("kid9@e.ru", "olymp12345")
        self.stage = Stage.objects.get(season__year=2027, slug="otbor-1")

    def _create(self, **extra):
        self.client.force_login(self.organizer)
        data = {"stage": self.stage.pk, "number": 90, "title": "Новая задача",
                "statement_html": "Найдите $v_0$."}
        return self.client.post(reverse("contest:problem_new"), data | extra)

    def test_new_problem_is_invisible_to_participants(self):
        self._create(submit_for_review="1")
        problem = Problem.objects.get(number=90)
        self.assertEqual(problem.status, Problem.Status.PENDING)
        self.assertNotIn(problem, Problem.objects.visible())

    def test_draft_and_review_are_different_buttons(self):
        self._create(save_draft="1")
        self.assertEqual(Problem.objects.get(number=90).status, Problem.Status.DRAFT)

    def test_author_is_remembered(self):
        self._create()
        self.assertEqual(Problem.objects.get(number=90).created_by, self.organizer)

    def test_statement_is_required(self):
        response = self._create(statement_html="")
        self.assertIn("Нужно условие", response.content.decode())
        self.assertFalse(Problem.objects.filter(number=90).exists())

    def test_participant_cannot_add_problems(self):
        self.client.force_login(self.kid)
        self.assertEqual(self.client.get(reverse("contest:problem_new")).status_code, 403)

    def test_approved_problem_waits_for_the_stage_to_start(self):
        """Одобрить можно заранее, но участники увидят задачу только с начала этапа."""
        self._create(submit_for_review="1")
        problem = Problem.objects.get(number=90)
        problem.status = Problem.Status.APPROVED
        problem.save()
        self.stage.starts_at = timezone.now() + timedelta(days=30)
        self.stage.save()
        self.assertNotIn(problem, Problem.objects.visible())

        self.stage.starts_at = timezone.now() - timedelta(minutes=1)
        self.stage.save()
        self.assertIn(problem, Problem.objects.visible())

    def test_admin_approves_on_the_site(self):
        """Администратор одобряет и правит задачу без Django-админки."""
        self._create(submit_for_review="1")
        problem = Problem.objects.get(number=90)
        admin = User.objects.get(email="admin@example.ru")
        self.client.force_login(admin)
        page = self.client.get(reverse("contest:problem_edit", args=[problem.pk])).content.decode()
        self.assertIn("Сохранить и одобрить", page)

        data = {"stage": self.stage.pk, "number": 90, "title": "Новая задача (исправлено)",
                "statement_html": "Найдите $v_0$.", "approve": "1"}
        self.client.post(reverse("contest:problem_edit", args=[problem.pk]), data)
        problem.refresh_from_db()
        self.assertEqual(problem.status, Problem.Status.APPROVED)
        self.assertEqual(problem.title, "Новая задача (исправлено)")

    def test_admin_returns_problem_with_a_comment(self):
        self._create(submit_for_review="1")
        problem = Problem.objects.get(number=90)
        self.client.force_login(User.objects.get(email="admin@example.ru"))
        data = {"stage": self.stage.pk, "number": 90, "title": "Новая задача",
                "statement_html": "Найдите $v_0$.", "reject": "1"}
        url = reverse("contest:problem_edit", args=[problem.pk])

        self.client.post(url, data)  # без комментария — не принимается
        problem.refresh_from_db()
        self.assertEqual(problem.status, Problem.Status.PENDING)

        self.client.post(url, data | {"moderation_comment": "Уточните условие."})
        problem.refresh_from_db()
        self.assertEqual(problem.status, Problem.Status.REJECTED)
        self.assertEqual(problem.moderation_comment, "Уточните условие.")

    def test_organizer_cannot_approve(self):
        self._create(submit_for_review="1")
        problem = Problem.objects.get(number=90)
        self.client.force_login(self.organizer)
        data = {"stage": self.stage.pk, "number": 90, "title": "Новая задача",
                "statement_html": "Найдите $v_0$.", "approve": "1"}
        self.client.post(reverse("contest:problem_edit", args=[problem.pk]), data)
        problem.refresh_from_db()
        self.assertNotEqual(problem.status, Problem.Status.APPROVED)

    def test_online_tour_announces_start_date_before_it_begins(self):
        self.stage.starts_at = timezone.now() + timedelta(days=30)
        self.stage.save()
        html = self.client.get(reverse("contest:problem_list")).content.decode()
        self.assertIn("Этап начнётся", html)
        self.assertNotIn("Приём решений закрыт", html)

    def test_organizer_sees_only_own_problems(self):
        self._create()
        self.client.force_login(self.other)
        html = self.client.get(reverse("contest:problem_manage")).content.decode()
        self.assertNotIn("Новая задача", html)

    def test_any_organizer_can_review_the_problem(self):
        self._create()
        problem = Problem.objects.get(number=90)
        submission = Submission.objects.create(user=self.kid, problem=problem)

        self.client.force_login(self.other)
        response = self.client.get(reverse("contest:review_detail", args=[submission.pk]))
        self.assertEqual(response.status_code, 200)

    def test_participant_cannot_review_problem(self):
        self._create()
        problem = Problem.objects.get(number=90)
        submission = Submission.objects.create(user=self.kid, problem=problem)

        self.client.force_login(self.kid)
        response = self.client.get(reverse("contest:review_detail", args=[submission.pk]))
        self.assertEqual(response.status_code, 403)

    def test_editing_a_rejected_problem_returns_it_to_drafts(self):
        self._create()
        problem = Problem.objects.get(number=90)
        problem.status = Problem.Status.REJECTED
        problem.save()

        self.client.force_login(self.organizer)
        self.client.post(reverse("contest:problem_edit", args=[problem.pk]),
                         {"stage": self.stage.pk, "number": 90, "title": "Новая задача",
                          "statement_html": "Исправил."})
        problem.refresh_from_db()
        self.assertEqual(problem.status, Problem.Status.DRAFT)

    def test_max_score_field_rendered_in_forms(self):
        self.client.force_login(self.organizer)
        new_page = self.client.get(reverse("contest:problem_new")).content.decode()
        self.assertIn('name="max_score"', new_page)
        self.assertIn("Максимальный балл", new_page)

        self._create(max_score="10")
        problem = Problem.objects.get(number=90)
        edit_page = self.client.get(reverse("contest:problem_edit", args=[problem.pk])).content.decode()
        self.assertIn('name="max_score"', edit_page)
        self.assertIn('value="10"', edit_page)

    def test_max_score_can_be_set_on_creation(self):
        self._create(max_score="15.5")
        problem = Problem.objects.get(number=90)
        self.assertEqual(problem.max_score, Decimal("15.5"))

    def test_max_score_is_optional_on_creation(self):
        self._create(max_score="")
        problem = Problem.objects.get(number=90)
        self.assertIsNone(problem.max_score)

    def test_max_score_validation_rejects_non_positive(self):
        response = self._create(max_score="-5")
        self.assertIn("Максимальный балл должен быть больше нуля", response.content.decode())
        self.assertFalse(Problem.objects.filter(number=90).exists())

        response = self._create(max_score="0")
        self.assertIn("Максимальный балл должен быть больше нуля", response.content.decode())
        self.assertFalse(Problem.objects.filter(number=90).exists())

    def test_max_score_can_be_edited_and_cleared(self):
        self._create(max_score="10")
        problem = Problem.objects.get(number=90)
        self.assertEqual(problem.max_score, Decimal("10"))

        self.client.force_login(self.organizer)
        url = reverse("contest:problem_edit", args=[problem.pk])

        # Изменяем балл
        self.client.post(url, {
            "stage": self.stage.pk, "number": 90, "title": "Новая задача",
            "statement_html": "Найдите $v_0$.", "max_score": "25",
        })
        problem.refresh_from_db()
        self.assertEqual(problem.max_score, Decimal("25"))

        # Очищаем балл
        self.client.post(url, {
            "stage": self.stage.pk, "number": 90, "title": "Новая задача",
            "statement_html": "Найдите $v_0$.", "max_score": "",
        })
        problem.refresh_from_db()
        self.assertIsNone(problem.max_score)


class ManagerViewTest(TestCase):
    """Организатор и админ управляют, а не участвуют: вид сайта у них другой."""

    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)

    def setUp(self):
        self.organizer = User.objects.get(email="organizer@example.ru")
        self.kid = User.objects.get(email="student@example.ru")
        self.problem = open_problem(author=self.organizer)

    def test_manager_gets_tools_instead_of_the_upload_form(self):
        self.client.force_login(self.organizer)
        html = self.client.get(reverse("contest:problem_detail", args=[self.problem.pk])).content.decode()
        self.assertNotIn("Сдать решение", html)
        self.assertIn("Редактировать задачу", html)

    def test_participant_still_gets_the_upload_form(self):
        self.client.force_login(self.kid)
        html = self.client.get(reverse("contest:problem_detail", args=[self.problem.pk])).content.decode()
        self.assertIn("Сдать решение", html)
        self.assertNotIn("Редактировать задачу", html)

    def test_manager_is_not_offered_the_practice_problem(self):
        self.client.force_login(self.organizer)
        html = self.client.get("/online/").content.decode()
        self.assertNotIn("Проверить, что всё работает", html)

    def test_max_score_is_not_shown_to_anyone(self):
        """Максимум за задачу участникам не показывается."""
        self.client.force_login(self.kid)
        html = self.client.get(reverse("contest:problem_detail", args=[self.problem.pk])).content.decode()
        self.assertNotIn("максимум", html.lower())

    def test_formulas_and_figure_survive_to_the_page(self):
        self.problem.statement_html = "Скорость $v_0 = \\sqrt{2gh}$."
        self.problem.save()
        self.client.force_login(self.kid)  # задачи — только вошедшим
        html = self.client.get(reverse("contest:problem_detail", args=[self.problem.pk])).content.decode()
        # Формулы разбирает KaTeX в браузере — на сервере важно лишь,
        # что исходный текст дошёл целым и блок помечен классом math.
        self.assertIn("\\sqrt{2gh}", html)
        self.assertIn('class="card prose math"', html)


class ScoringTest(TestCase):
    """Итоги считаются в одном месте: задачи не равнозначны."""

    def test_unchecked_problem_is_not_a_zero(self):
        """«Не проверено» и «ноль баллов» — разные вещи."""
        from apps.contest.scoring import total

        problem = Problem(number=1, title="З")
        self.assertEqual(total([(problem, None), (problem, Decimal("5"))]), Decimal("5"))

    def test_empty_ledger_gives_zero_not_an_error(self):
        from apps.contest.scoring import total

        self.assertEqual(total([]), Decimal(0))

    def test_weights_are_applied_through_one_place(self):
        """Когда веса появятся, они должны подействовать везде сразу."""
        from unittest.mock import patch

        from apps.contest import scoring

        problem = Problem(number=1, title="З")
        with patch.object(scoring, "problem_weight", return_value=Decimal(2)):
            self.assertEqual(scoring.total([(problem, Decimal("5"))]), Decimal("10"))


@override_settings(MEDIA_ROOT=tempfile.mkdtemp(prefix="olymp-test-media-"))
class LastSubmissionTest(TestCase):
    """Участник видит, что именно он отправил, и может открыть свой файл."""

    def setUp(self):
        now = timezone.now()
        season = Season.objects.create(year=2098, slug="ls", title="S", is_active=True, is_published=True)
        self.stage = Stage.objects.create(
            season=season, kind=Stage.Kind.ONLINE, slug="on", title="Этап",
            starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=1), is_published=True,
        )
        self.problem = Problem.objects.create(stage=self.stage, number=1, title="Орбита",
                                              status=Problem.Status.APPROVED)
        self.kid = make_eligible(User.objects.create_user("kid@e.ru", "olymp12345"))
        self.client.force_login(self.kid)

    def _send(self, name="reshenie.pdf", answer=""):
        f = SimpleUploadedFile(name, b"%PDF-1.4 test", content_type="application/pdf")
        return self.client.post(reverse("contest:submit", args=[self.problem.pk]),
                                {"files": [f], "answer": answer, "comment": ""})

    def _page(self):
        return self.client.get(reverse("contest:problem_detail", args=[self.problem.pk])).content.decode()

    def test_nothing_is_shown_before_the_first_attempt(self):
        self.assertNotIn("Ваше последнее решение", self._page())

    def test_last_attempt_is_shown_with_its_file(self):
        response = self._send(answer="42 км/с")
        self.assertRedirects(response, reverse("contest:problem_detail", args=[self.problem.pk]) + "#my-solution")
        html = self._page()
        self.assertIn("Ваше последнее решение", html)
        self.assertIn("reshenie.pdf", html)
        self.assertIn("42 км/с", html)
        self.assertIn("ждёт проверки", html)

    def test_older_attempts_go_to_history(self):
        self._send("pervoe.pdf")
        self._send("vtoroe.pdf")
        html = self._page()
        self.assertIn("Предыдущие версии (1)", html)
        # Последняя версия — в карточке, первая — ниже, в истории.
        self.assertLess(html.index("vtoroe.pdf"), html.index("pervoe.pdf"))

    def test_score_is_hidden_until_results_are_published(self):
        self._send()
        sub = Submission.objects.get(user=self.kid)
        Grade.objects.create(submission=sub, score=Decimal(7), comment="Нет рисунка орбиты",
                             status=Grade.Status.GRADED)
        html = self._page()
        self.assertNotIn("Нет рисунка орбиты", html)
        self.assertIn("Балл появится", html)

        self.stage.results_published = True
        self.stage.save()
        html = self._page()
        self.assertIn("Нет рисунка орбиты", html)

    def test_owner_can_open_the_file(self):
        self._send()
        sf = SubmissionFile.objects.get()
        response = self.client.get(sf.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"%PDF-1.4 test")
        self.assertIn("inline", response["Content-Disposition"])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("attachment", self.client.get(sf.get_absolute_url() + "?download=1")["Content-Disposition"])

    def test_submission_file_is_image(self):
        self._send("решение.pdf")
        sf = SubmissionFile.objects.get()
        self.assertFalse(sf.is_image)

        img_file = SimpleUploadedFile("scan.jpg", b"\xff\xd8\xff", content_type="image/jpeg")
        sf_img = SubmissionFile.objects.create(submission=sf.submission, file=img_file)
        self.assertTrue(sf_img.is_image)

    def test_other_participant_cannot_open_the_file(self):
        self._send()
        sf = SubmissionFile.objects.get()
        self.client.force_login(User.objects.create_user("other@e.ru", "olymp12345"))
        self.assertEqual(self.client.get(sf.get_absolute_url()).status_code, 404)

    def test_anonymous_is_sent_to_login(self):
        self._send()
        sf = SubmissionFile.objects.get()
        self.client.logout()
        self.assertEqual(self.client.get(sf.get_absolute_url()).status_code, 302)

    def test_reviewer_of_the_problem_can_open_the_file(self):
        self._send()
        sf = SubmissionFile.objects.get()
        other_kid = User.objects.create_user("kid_other@e.ru", "olymp12345", role=User.Role.PARTICIPANT)
        self.client.force_login(other_kid)
        self.assertEqual(self.client.get(sf.get_absolute_url()).status_code, 404)
        organizer = User.objects.create_user("org@e.ru", "olymp12345", role=User.Role.ORGANIZER)
        self.client.force_login(organizer)
        self.assertEqual(self.client.get(sf.get_absolute_url()).status_code, 200)

    @override_settings(PROTECTED_MEDIA_ACCEL_PREFIX="/protected-media/")
    def test_behind_nginx_the_file_is_handed_over_by_accel_redirect(self):
        self._send("решение.pdf")
        sf = SubmissionFile.objects.get()
        response = self.client.get(sf.get_absolute_url())
        self.assertTrue(response["X-Accel-Redirect"].startswith("/protected-media/solutions/"))
        self.assertEqual(response.content, b"")

    def test_list_shows_when_the_problem_was_submitted(self):
        self._send()
        html = self.client.get(reverse("contest:problem_list")).content.decode()
        self.assertIn("#my-solution", html)


class SecurityTest(TestCase):
    """Найденные при аудите дыры — чтобы не вернулись."""

    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)

    def setUp(self):
        self.organizer = User.objects.get(email="organizer@example.ru")
        self.kid = User.objects.get(email="student@example.ru")

    def test_script_in_statement_is_removed(self):
        """Скрипт в условии не выполняется ни у участника, ни у администратора."""
        problem = open_problem(author=self.organizer)
        problem.statement_html = ('<p onclick="steal()">Найдите $v$.</p><script>steal()</script>'
                                  '<img src="x" onerror="steal()"><a href="javascript:steal()">x</a>')
        problem.save()
        self.client.force_login(self.kid)
        html = self.client.get(reverse("contest:problem_detail", args=[problem.pk])).content.decode()
        self.assertIn("Найдите $v$.", html)
        for bad in ("<script>steal", "onclick=", "onerror=", "javascript:steal"):
            self.assertNotIn(bad, html)

    def test_statement_is_cleaned_when_saved(self):
        stage = Stage.objects.get(season__year=2027, slug="otbor-1")
        self.client.force_login(self.organizer)
        self.client.post(reverse("contest:problem_new"), {
            "stage": stage.pk, "number": 77, "title": "З",
            "statement_html": "<p>Условие</p><script>alert(1)</script>"})
        self.assertEqual(Problem.objects.get(number=77).statement_html, "<p>Условие</p>")

    def test_back_link_cannot_lead_off_site(self):
        problem = open_problem(author=self.organizer)
        submission = Submission.objects.create(user=self.kid, problem=problem)
        self.client.force_login(self.organizer)
        url = reverse("contest:review_detail", args=[submission.pk])
        queue = reverse("contest:review_list")
        for bad in ("javascript:alert(1)", "https://evil.example/", "//evil.example/"):
            with self.subTest(back=bad):
                page = self.client.get(url, {"back": bad})
                self.assertEqual(page.context["back"], queue)
                saved = self.client.post(url, {"score": "1", "comment": "", "status": "graded",
                                               "back": bad})
                self.assertEqual(saved["Location"], queue)
        # Своя очередь с фильтрами по-прежнему работает.
        good = f"{queue}?problem={problem.pk}&status=todo"
        self.assertEqual(self.client.get(url, {"back": good}).context["back"], good)

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp(prefix="olymp-test-media-"),
                       MAX_ATTEMPTS_PER_PROBLEM=2)
    def test_attempts_per_problem_are_limited(self):
        problem = open_problem()
        self.client.force_login(self.kid)
        for _ in range(3):
            f = SimpleUploadedFile("r.pdf", b"%PDF", content_type="application/pdf")
            self.client.post(reverse("contest:submit", args=[problem.pk]), {"files": [f]})
        self.assertEqual(Submission.objects.filter(user=self.kid, problem=problem).count(), 2)

    def test_organizer_cannot_submit_solutions(self):
        problem = open_problem()
        self.client.force_login(self.organizer)
        f = SimpleUploadedFile("r.pdf", b"%PDF", content_type="application/pdf")
        response = self.client.post(reverse("contest:submit", args=[problem.pk]), {"files": [f]})
        self.assertEqual(response.status_code, 403)

    def test_attachment_upload_path_works(self):
        """Материалы к задаче из админки раньше падали с ошибкой 500."""
        from apps.contest.models import ProblemAttachment, problem_upload_path

        problem = open_problem()
        path = problem_upload_path(ProblemAttachment(problem=problem), "data.csv")
        self.assertTrue(path.endswith("/data.csv"))
        # Имя файла задачи не угадать: в пути случайная папка.
        self.assertNotEqual(problem_upload_path(problem, "a.png"), problem_upload_path(problem, "a.png"))


@override_settings(MEDIA_ROOT=tempfile.mkdtemp(prefix="olymp-test-media-"))
class ProblemAttachmentsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)

    def setUp(self):
        self.organizer = User.objects.get(email="organizer@example.ru")
        self.participant = User.objects.get(email="student@example.ru")
        make_eligible(self.participant)
        self.problem = open_problem(author=self.organizer)

    def test_problem_attachment_model_methods(self):
        f = SimpleUploadedFile("data_table.csv", b"x,y\n1,2\n3,4", content_type="text/csv")
        att = ProblemAttachment(problem=self.problem, file=f)
        att.save()

        self.assertEqual(att.original_name, "data_table.csv")
        self.assertEqual(att.filename, "data_table.csv")
        self.assertEqual(att.title, "data_table.csv")
        self.assertEqual(str(att), "data_table.csv")
        self.assertFalse(att.is_image)

        # Проверяем изображение
        img_f = SimpleUploadedFile("schema.png", b"\x89PNG\r\n\x1a\n", content_type="image/png")
        img_att = ProblemAttachment(problem=self.problem, file=img_f)
        img_att.save()
        self.assertTrue(img_att.is_image)

        att.delete()
        self.assertFalse(ProblemAttachment.objects.filter(pk=att.pk).exists())

    def test_problem_new_upload_multiple_files_of_different_formats(self):
        self.client.force_login(self.organizer)
        url = reverse("contest:problem_new")

        file1 = SimpleUploadedFile("drawing.png", b"\x89PNG\r\n\x1a\n", content_type="image/png")
        file2 = SimpleUploadedFile("dataset.csv", b"a,b\n1,2", content_type="text/csv")
        file3 = SimpleUploadedFile("manual.pdf", b"%PDF-1.4 sample", content_type="application/pdf")
        file4 = SimpleUploadedFile("code.py", b"print('test')", content_type="text/plain")
        file5 = SimpleUploadedFile("archive.zip", b"PK\x03\x04", content_type="application/zip")

        response = self.client.post(
            url,
            {
                "stage": self.problem.stage.pk,
                "number": "99",
                "title": "Многофайловая задача",
                "statement_html": "Условие с разными файлами.",
                "max_score": "15",
                "attachments": [file1, file2, file3, file4, file5],
                "save_draft": "1",
            },
        )
        self.assertEqual(response.status_code, 302)
        created_problem = Problem.objects.get(number="99", stage=self.problem.stage)
        attachments = list(created_problem.attachments.order_by("created_at"))
        self.assertEqual(len(attachments), 5)
        names = {a.filename for a in attachments}
        self.assertEqual(names, {"drawing.png", "dataset.csv", "manual.pdf", "code.py", "archive.zip"})

    def test_problem_edit_add_and_delete_attachments(self):
        self.client.force_login(self.organizer)
        att1 = ProblemAttachment.objects.create(
            problem=self.problem,
            file=SimpleUploadedFile("first.txt", b"1"),
            original_name="first.txt",
        )
        att2 = ProblemAttachment.objects.create(
            problem=self.problem,
            file=SimpleUploadedFile("second.txt", b"2"),
            original_name="second.txt",
        )

        edit_url = reverse("contest:problem_edit", args=[self.problem.pk])
        new_file = SimpleUploadedFile("third.csv", b"3", content_type="text/csv")

        response = self.client.post(
            edit_url,
            {
                "stage": self.problem.stage.pk,
                "number": self.problem.number,
                "title": self.problem.title,
                "statement_html": "Новое условие.",
                "attachments": [new_file],
                "delete_attachments": [str(att1.pk)],
                "save_draft": "1",
            },
        )
        self.assertEqual(response.status_code, 302)

        self.assertFalse(ProblemAttachment.objects.filter(pk=att1.pk).exists())
        self.assertTrue(ProblemAttachment.objects.filter(pk=att2.pk).exists())
        self.assertTrue(self.problem.attachments.filter(original_name="third.csv").exists())

    def test_problem_attachment_delete_view(self):
        att = ProblemAttachment.objects.create(
            problem=self.problem,
            file=SimpleUploadedFile("to_delete.txt", b"bye"),
            original_name="to_delete.txt",
        )
        delete_url = reverse("contest:problem_attachment_delete", args=[self.problem.pk, att.pk])

        # Участник не может удалить
        self.client.force_login(self.participant)
        resp = self.client.post(delete_url)
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(ProblemAttachment.objects.filter(pk=att.pk).exists())

        # Организатор может удалить
        self.client.force_login(self.organizer)
        resp = self.client.post(delete_url)
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(ProblemAttachment.objects.filter(pk=att.pk).exists())

    def test_problem_detail_renders_attachments(self):
        img_att = ProblemAttachment.objects.create(
            problem=self.problem,
            file=SimpleUploadedFile("diagram.png", b"\x89PNG\r\n\x1a\n"),
            original_name="diagram.png",
            title="Диаграмма эксперимента",
        )
        doc_att = ProblemAttachment.objects.create(
            problem=self.problem,
            file=SimpleUploadedFile("experiment_data.csv", b"time,val\n0,1"),
            original_name="experiment_data.csv",
        )

        self.client.force_login(self.participant)
        detail_url = reverse("contest:problem_detail", args=[self.problem.pk])
        resp = self.client.get(detail_url)
        self.assertEqual(resp.status_code, 200)

        html = resp.content.decode()
        self.assertIn("problem-figure", html)
        self.assertIn(img_att.file.url, html)
        self.assertIn("Диаграмма эксперимента", html)
        self.assertIn("Материалы к задаче", html)
        self.assertIn(doc_att.file.url, html)
        self.assertIn("experiment_data.csv", html)

    def test_attachment_size_limit(self):
        from apps.contest.forms import ProblemForm
        from django.conf import settings

        big_content = b"x" * (settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024 + 1024)
        big_file = SimpleUploadedFile("big.zip", big_content, content_type="application/zip")
        form = ProblemForm(
            data={
                "stage": self.problem.stage.pk,
                "number": "100",
                "title": "Большой файл",
                "statement_html": "Условие.",
            },
            files={"attachments": [big_file]},
        )
        self.assertFalse(form.is_valid())
        self.assertIn("attachments", form.errors)
        self.assertIn("Файл больше", form.errors["attachments"][0])

    def test_problem_upload_path_resilience(self):
        from apps.contest.models import problem_upload_path

        # Unbound attachment (no problem assigned)
        att = ProblemAttachment()
        path1 = problem_upload_path(att, "unbound.txt")
        self.assertTrue(path1.endswith("/unbound.txt"))
        self.assertTrue(path1.startswith("problems/"))

        # Problem without stage
        prob = Problem()
        path2 = problem_upload_path(prob, "nostage.png")
        self.assertTrue(path2.endswith("/nostage.png"))
        self.assertTrue(path2.startswith("problems/"))

        # Attached to problem
        att_with_problem = ProblemAttachment(problem=self.problem)
        path3 = problem_upload_path(att_with_problem, "attached.pdf")
        self.assertIn(self.problem.stage.slug, path3)

    def test_empty_attachment_properties(self):
        att = ProblemAttachment()
        self.assertEqual(att.filename, "")
        self.assertFalse(att.is_image)

    def test_problem_new_with_figure_and_attachments(self):
        import io
        from PIL import Image

        self.client.force_login(self.organizer)
        url = reverse("contest:problem_new")

        buf = io.BytesIO()
        Image.new("RGB", (10, 10), color="blue").save(buf, format="PNG")
        fig = SimpleUploadedFile("figure.png", buf.getvalue(), content_type="image/png")
        att = SimpleUploadedFile("notes.txt", b"important data", content_type="text/plain")

        response = self.client.post(
            url,
            {
                "stage": self.problem.stage.pk,
                "number": "101",
                "title": "Задача с рисунком и файлами",
                "statement_html": "Текст условия.",
                "figure": fig,
                "figure_caption": "Схема установки",
                "attachments": [att],
                "save_draft": "1",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        prob = Problem.objects.get(number="101", stage=self.problem.stage)
        self.assertTrue(bool(prob.figure))
        self.assertEqual(prob.figure_caption, "Схема установки")
        self.assertEqual(prob.attachments.count(), 1)
        self.assertEqual(prob.attachments.first().filename, "notes.txt")


class ProblemAdminAuthorFieldTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_user = User.objects.create_superuser("admin_author_test@example.com", "pass12345")
        cls.organizer_user = User.objects.create_user(
            "org_author_test@example.com", "pass12345", role=User.Role.ORGANIZER
        )
        cls.participant_user = User.objects.create_user(
            "student_author_test@example.com", "pass12345", role=User.Role.PARTICIPANT
        )

    def test_autocomplete_shows_only_organizers_and_admins(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(
            reverse("admin:autocomplete"),
            {"app_label": "contest", "model_name": "problem", "field_name": "created_by", "term": ""},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        result_ids = [int(item["id"]) for item in data["results"]]
        self.assertIn(self.admin_user.pk, result_ids)
        self.assertIn(self.organizer_user.pk, result_ids)
        self.assertNotIn(self.participant_user.pk, result_ids)

    def test_problem_form_queryset_excludes_participants(self):
        from django.contrib.admin.sites import site
        from django.test import RequestFactory

        request = RequestFactory().get("/admin/contest/problem/add/")
        request.user = self.admin_user
        problem_admin = site._registry[Problem]
        form = problem_admin.get_form(request)()
        queryset = form.fields["created_by"].queryset
        self.assertIn(self.admin_user, queryset)
        self.assertIn(self.organizer_user, queryset)
        self.assertNotIn(self.participant_user, queryset)


class OnlineReviewMatrixTests(TestCase):
    """Тесты сводной матрицы проверки дистанционного тура и отображения сканов в кабинете."""

    def setUp(self):
        from decimal import Decimal

        from django.core.files.uploadedfile import SimpleUploadedFile


        now = timezone.now()
        self.season = Season.objects.create(year=2099, slug="s2099", title="Сезон 2099", is_active=True, is_published=True)
        self.stage_online = Stage.objects.create(
            season=self.season,
            kind=Stage.Kind.ONLINE,
            slug="online-round",
            title="Дистанционный тур",
            starts_at=now - timedelta(days=2),
            ends_at=now + timedelta(days=5),
            is_published=True,
            order=1,
        )
        self.author1 = User.objects.create_user("author1@b.ru", "pass12345", role=User.Role.ORGANIZER)
        self.author2 = User.objects.create_user("author2@b.ru", "pass12345", role=User.Role.ORGANIZER)
        self.reviewer = User.objects.create_user("reviewer@b.ru", "pass12345", role=User.Role.ORGANIZER)

        self.p1 = Problem.objects.create(
            stage=self.stage_online, number="1.1", title="Задача 1.1",
            max_score=Decimal("10"), created_by=self.author1, status=Problem.Status.APPROVED,
        )
        self.p2 = Problem.objects.create(
            stage=self.stage_online, number="1.2", title="Задача 1.2",
            max_score=Decimal("10"), created_by=self.author2, status=Problem.Status.APPROVED,
        )

        self.kid1 = User.objects.create_user("kid_matrix1@b.ru", "pass12345", role=User.Role.PARTICIPANT)
        self.sub1_1 = Submission.objects.create(user=self.kid1, problem=self.p1)
        test_file = SimpleUploadedFile("solution1.pdf", b"%PDF-1.4 sample", content_type="application/pdf")
        self.sf1 = SubmissionFile.objects.create(submission=self.sub1_1, file=test_file)

        self.sub1_2 = Submission.objects.create(user=self.kid1, problem=self.p2)

    def test_matrix_view_rendered_for_reviewer(self):
        self.client.force_login(self.reviewer)
        url = reverse("contest:review_list")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

        # Ссылки на условия задач
        self.assertContains(resp, self.p1.get_absolute_url())
        self.assertContains(resp, self.p2.get_absolute_url())

        # Файлы решений
        self.assertContains(resp, "solution1.pdf")
        self.assertContains(resp, self.sf1.get_absolute_url())
        self.assertNotContains(resp, self.sf1.file.url)

        # Поля ввода
        self.assertContains(resp, f"score_{self.sub1_1.pk}")

    def test_ajax_grade_and_real_number_scores(self):
        self.client.force_login(self.reviewer)
        url = reverse("contest:review_save_grade")

        # Дробный балл (нецелое число) 8.5
        resp = self.client.post(
            url,
            {"submission_id": self.sub1_1.pk, "score": "8.5"},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["total"], "8.5")

        grade = Grade.objects.get(submission=self.sub1_1)
        self.assertEqual(grade.score, Decimal("8.5"))
        self.assertEqual(grade.reviewer, self.reviewer)

        # Добавляем балл 1.25 за вторую задачу
        resp = self.client.post(
            url,
            {"submission_id": self.sub1_2.pk, "score": "1.25"},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["total"], "9.75")

        # Очищаем первую оценку
        resp = self.client.post(
            url,
            {"submission_id": self.sub1_1.pk, "score": ""},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["total"], "1.25")

        grade.refresh_from_db()
        self.assertIsNone(grade.score)
        self.assertEqual(grade.status, Grade.Status.NEW)

    def test_negative_score_rejected(self):
        self.client.force_login(self.reviewer)
        url = reverse("contest:review_save_grade")
        resp = self.client.post(
            url,
            {"submission_id": self.sub1_1.pk, "score": "-5"},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)

    def test_ajax_score_above_max_rejected(self):
        self.client.force_login(self.reviewer)
        url = reverse("contest:review_save_grade")
        resp = self.client.post(
            url,
            {"submission_id": self.sub1_1.pk, "score": "999"},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("превышать максимум", resp.json().get("error", ""))
        self.assertFalse(Grade.objects.filter(submission=self.sub1_1).exists())

    def test_bulk_save_score_above_max_rejected(self):
        self.client.force_login(self.reviewer)
        url = reverse("contest:review_list")
        resp = self.client.post(
            url,
            {f"score_{self.sub1_1.pk}": "999"},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn("превышает максимум", content)
        self.assertNotIn("Сохранено оценок:", content)
        self.assertFalse(Grade.objects.filter(submission=self.sub1_1).exists())

    def test_bulk_save_valid_score_accepted(self):
        self.client.force_login(self.reviewer)
        url = reverse("contest:review_list")
        resp = self.client.post(
            url,
            {f"score_{self.sub1_1.pk}": "8"},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn("Сохранено оценок: 1", content)
        grade = Grade.objects.get(submission=self.sub1_1)
        self.assertEqual(grade.score, Decimal("8"))

    def test_ajax_dash_scores_interpreted_as_zero(self):
        self.client.force_login(self.reviewer)
        url = reverse("contest:review_save_grade")
        dashes = ["-", "–", "—", "--", " - "]
        for dash in dashes:
            resp = self.client.post(
                url,
                {"submission_id": self.sub1_1.pk, "score": dash},
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["status"], "ok")
            grade = Grade.objects.get(submission=self.sub1_1)
            self.assertEqual(grade.score, Decimal("0"))
            self.assertTrue(grade.is_dash)
            self.assertEqual(grade.status, Grade.Status.GRADED)
            score = Score.objects.get(registration__user=self.sub1_1.user, problem=self.sub1_1.problem)
            self.assertEqual(score.points, Decimal("0"))
            self.assertTrue(score.is_dash)

    def test_bulk_save_dash_interpreted_as_zero_and_rendered_as_dash(self):
        self.client.force_login(self.reviewer)
        url = reverse("contest:review_list")
        resp = self.client.post(
            url,
            {f"score_{self.sub1_1.pk}": "-"},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn("Сохранено оценок: 1", content)
        grade = Grade.objects.get(submission=self.sub1_1)
        self.assertEqual(grade.score, Decimal("0"))
        self.assertTrue(grade.is_dash)

        # В таблице для организаторов отображается именно форма прочерка "–"
        get_resp = self.client.get(url)
        self.assertEqual(get_resp.status_code, 200)
        html = get_resp.content.decode()
        self.assertIn(f'name="score_{self.sub1_1.pk}"\n                           value="–"', html)

    def test_review_detail_dash_interpreted_as_zero(self):
        self.client.force_login(self.author1)
        url = reverse("contest:review_detail", args=[self.sub1_1.pk])
        resp = self.client.post(
            url,
            {"score": "-", "comment": "Не решено", "status": Grade.Status.GRADED},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        grade = Grade.objects.get(submission=self.sub1_1)
        self.assertEqual(grade.score, Decimal("0"))
        self.assertTrue(grade.is_dash)
        score = Score.objects.get(registration__user=self.sub1_1.user, problem=self.sub1_1.problem)
        self.assertEqual(score.points, Decimal("0"))
        self.assertTrue(score.is_dash)

    def test_zero_and_dash_do_not_replace_each_other_in_review(self):
        self.client.force_login(self.reviewer)
        save_url = reverse("contest:review_save_grade")
        list_url = reverse("contest:review_list")

        # 1. Ставим ноль ("0") через AJAX
        resp = self.client.post(
            save_url,
            {"submission_id": self.sub1_1.pk, "score": "0"},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        grade = Grade.objects.get(submission=self.sub1_1)
        self.assertEqual(grade.score, Decimal("0"))
        self.assertFalse(grade.is_dash)
        score = Score.objects.get(registration__user=self.sub1_1.user, problem=self.sub1_1.problem)
        self.assertEqual(score.points, Decimal("0"))
        self.assertFalse(score.is_dash)

        # При перезаходе на сайт (GET) ноль остаётся нулём, а не прочерком
        resp = self.client.get(list_url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn(f'name="score_{self.sub1_1.pk}"\n                           value="0"', html)
        self.assertNotIn(f'name="score_{self.sub1_1.pk}"\n                           value="–"', html)

        # 2. Ставим прочерк ("-") через AJAX
        resp = self.client.post(
            save_url,
            {"submission_id": self.sub1_1.pk, "score": "-"},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        grade.refresh_from_db()
        self.assertEqual(grade.score, Decimal("0"))
        self.assertTrue(grade.is_dash)
        score.refresh_from_db()
        self.assertEqual(score.points, Decimal("0"))
        self.assertTrue(score.is_dash)

        # При перезаходе на сайт (GET) прочерк остаётся прочерком, а не нулём
        resp = self.client.get(list_url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertIn(f'name="score_{self.sub1_1.pk}"\n                           value="–"', html)
        self.assertNotIn(f'name="score_{self.sub1_1.pk}"\n                           value="0"', html)

        # 3. Меняем обратно с прочерка на ноль через групповое сохранение (POST)
        resp = self.client.post(
            list_url,
            {f"score_{self.sub1_1.pk}": "0"},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        grade.refresh_from_db()
        self.assertEqual(grade.score, Decimal("0"))
        self.assertFalse(grade.is_dash)

        resp = self.client.get(list_url)
        html = resp.content.decode()
        self.assertIn(f'name="score_{self.sub1_1.pk}"\n                           value="0"', html)

        # 4. Проверяем форму страницы одного решения (review_detail)
        detail_url = reverse("contest:review_detail", args=[self.sub1_1.pk])
        resp = self.client.get(detail_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'value="0"')

        # Сохраняем прочерк через review_detail
        resp = self.client.post(
            detail_url,
            {"score": "–", "comment": "", "status": Grade.Status.GRADED},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        grade.refresh_from_db()
        self.assertEqual(grade.score, Decimal("0"))
        self.assertTrue(grade.is_dash)

        resp = self.client.get(detail_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'value="–"')

    def test_scoring_format_cell_score_zero_vs_dash(self):
        from apps.contest.scoring import CANONICAL_DASH, format_cell_score, is_dash

        self.assertFalse(is_dash(0))
        self.assertFalse(is_dash("0"))
        self.assertFalse(is_dash(Decimal("0")))
        self.assertTrue(is_dash("-"))
        self.assertTrue(is_dash("–"))
        self.assertTrue(is_dash("—"))

        # Ноль должен оставаться нулём
        self.assertEqual(format_cell_score(0), "0")
        self.assertEqual(format_cell_score(Decimal("0")), "0")
        self.assertEqual(format_cell_score(0, is_dash=False), "0")
        self.assertEqual(format_cell_score(Decimal("0"), is_dash=False), "0")

        # Прочерк должен быть каноническим прочерком
        self.assertEqual(format_cell_score(0, is_dash=True), CANONICAL_DASH)
        self.assertEqual(format_cell_score(Decimal("0"), is_dash=True), CANONICAL_DASH)
        self.assertEqual(format_cell_score("-"), CANONICAL_DASH)
        self.assertEqual(format_cell_score("–"), CANONICAL_DASH)

        # Пустые значения
        self.assertEqual(format_cell_score(None), "")
        self.assertEqual(format_cell_score(""), "")

        # Другие числа
        self.assertEqual(format_cell_score(Decimal("7.50")), "7.5")
        self.assertEqual(format_cell_score(10), "10")


    def test_my_submissions_shows_offline_scan_when_published(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.contest.models import Score
        from apps.participation.models import Registration, VenueBooking
        from apps.venues.models import Venue

        now = timezone.now()
        stage_offline = Stage.objects.create(
            season=self.season,
            kind=Stage.Kind.OFFLINE,
            slug="offline-tour",
            title="Очный тур",
            starts_at=now - timedelta(days=3),
            ends_at=now - timedelta(days=1),
            is_published=True,
            order=1,
            results_published=False,
        )
        venue = Venue.objects.create(
            title="Физтех",
            city="Долгопрудный",
            address="Первомайская 5",
            latitude=55.93,
            longitude=37.52,
            status=Venue.Status.APPROVED,
        )
        reg = Registration.objects.create(user=self.kid1, season=self.season)
        booking = VenueBooking.objects.create(
            registration=reg,
            stage=stage_offline,
            venue=venue,
            status=VenueBooking.Status.CONFIRMED,
            work_scan=SimpleUploadedFile("my_scan.pdf", b"%PDF-1.4 scan", content_type="application/pdf"),
        )
        p_off = Problem.objects.create(
            stage=stage_offline, number="1.1", title="Задача Очная",
            max_score=Decimal("10"), status=Problem.Status.APPROVED,
        )
        Score.objects.create(registration=reg, problem=p_off, points=Decimal("9"), venue=venue)

        self.client.force_login(self.kid1)
        url = reverse("contest:my_submissions")

        # Пока результаты не опубликованы — скан не показывается
        resp = self.client.get(url)
        self.assertNotContains(resp, "Скан проверенной работы")

        # Опубликовали результаты
        stage_offline.results_published = True
        stage_offline.save()

        resp = self.client.get(url)
        self.assertContains(resp, "Скан проверенной работы")
        self.assertContains(resp, booking.get_scan_url())
        self.assertContains(resp, "Задача Очная")
        self.assertNotContains(resp, reverse("contest:problem_detail", args=[p_off.pk]))


class ProblemSharingTest(TestCase):
    """Шейринг доступа к проверке задач между организаторами через «Мои задачи»."""

    def setUp(self):
        from apps.accounts.models import OrganizerProfile

        now = timezone.now()
        self.season = Season.objects.create(
            year=2030, slug="share-2030", title="Сезон 2030", is_active=True, is_published=True,
        )
        self.stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.ONLINE, slug="online-share",
            title="Дистанционный этап", order=1,
            starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=5),
            is_published=True,
        )
        self.admin = User.objects.create_superuser(
            "adm_share@e.ru", "olymp12345",
        )
        self.author = User.objects.create_user(
            "author_share@e.ru", "olymp12345", role=User.Role.ORGANIZER,
        )
        self.shared_org = User.objects.create_user(
            "shared_org@e.ru", "olymp12345", role=User.Role.ORGANIZER,
        )
        OrganizerProfile.objects.create(
            user=self.shared_org, last_name="Петров", first_name="Пётр",
        )
        self.other_org = User.objects.create_user(
            "other_org@e.ru", "olymp12345", role=User.Role.ORGANIZER,
        )
        self.participant = User.objects.create_user(
            "kid_share@e.ru", "olymp12345", role=User.Role.PARTICIPANT,
        )
        self.problem = Problem.objects.create(
            stage=self.stage,
            number="1",
            title="Расшаренная задача",
            statement_html="<p>Условие.</p>",
            status=Problem.Status.APPROVED,
            created_by=self.author,
        )
        self.submission = Submission.objects.create(user=self.participant, problem=self.problem)

    def _edit_payload(self, **extra):
        return {
            "stage": self.stage.pk,
            "number": "1",
            "title": "Расшаренная задача",
            "statement_html": "<p>Условие.</p>",
        } | extra

    def test_author_toggles_reviewer_instantly_via_ajax(self):
        import json

        self.client.force_login(self.author)
        edit_url = reverse("contest:problem_edit", args=[self.problem.pk])
        toggle_url = reverse("contest:problem_toggle_reviewer", args=[self.problem.pk])

        page = self.client.get(edit_url)
        self.assertContains(page, "Петров Пётр (shared_org@e.ru)")
        self.assertContains(page, toggle_url)
        self.assertNotIn("reviewers", page.context["form"].fields)
        candidate_ids = [c["user"].pk for c in page.context["reviewer_candidates"]]
        # Автор, админ и участник не предлагаются в списке.
        self.assertNotIn(self.author.pk, candidate_ids)
        self.assertNotIn(self.admin.pk, candidate_ids)
        self.assertNotIn(self.participant.pk, candidate_ids)

        # Выдаём доступ мгновенно.
        resp = self.client.post(
            toggle_url,
            data=json.dumps({"reviewer_id": self.shared_org.pk, "assigned": True}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 1)
        self.assertEqual(list(self.problem.reviewers.all()), [self.shared_org])

        # Сохранение основной формы НЕ сбрасывает назначенных проверяющих.
        save_resp = self.client.post(edit_url, self._edit_payload(title="Новое название"))
        self.assertRedirects(save_resp, edit_url)
        self.assertEqual(list(self.problem.reviewers.all()), [self.shared_org])

        # Снимаем доступ мгновенно.
        resp = self.client.post(
            toggle_url,
            data=json.dumps({"reviewer_id": self.shared_org.pk, "assigned": False}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 0)
        self.assertFalse(self.problem.reviewers.exists())

    def test_author_shares_problem_on_creation(self):
        self.client.force_login(self.author)
        resp = self.client.post(reverse("contest:problem_new"), {
            "stage": self.stage.pk,
            "number": "2",
            "title": "Новая с проверяющим",
            "statement_html": "<p>Условие 2.</p>",
            "reviewers": [self.shared_org.pk],
        })
        created = Problem.objects.get(number="2")
        self.assertRedirects(resp, reverse("contest:problem_edit", args=[created.pk]))
        self.assertEqual(list(created.reviewers.all()), [self.shared_org])

    def test_cannot_assign_participant_or_admin_or_author_via_toggle(self):
        import json

        self.client.force_login(self.author)
        toggle_url = reverse("contest:problem_toggle_reviewer", args=[self.problem.pk])
        for bad_user in (self.participant, self.admin, self.author):
            with self.subTest(bad_user=bad_user.email):
                resp = self.client.post(
                    toggle_url,
                    data=json.dumps({"reviewer_id": bad_user.pk, "assigned": True}),
                    content_type="application/json",
                )
                self.assertEqual(resp.status_code, 400)
                self.assertFalse(self.problem.reviewers.exists())

        # Некорректный payload тоже отклоняется.
        resp = self.client.post(toggle_url, data="not-json", content_type="application/json")
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(
            toggle_url,
            data=json.dumps({"reviewer_id": self.shared_org.pk, "assigned": "maybe"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)

    def test_shared_organizer_sees_problem_in_manage_with_review_only_access(self):
        import json

        self.problem.reviewers.add(self.shared_org)

        # Расшаренный организатор видит задачу в «Моих задачах» со ссылкой на проверку, но без правки.
        self.client.force_login(self.shared_org)
        manage_resp = self.client.get(reverse("contest:problem_manage"))
        self.assertEqual(manage_resp.status_code, 200)
        self.assertContains(manage_resp, "Расшаренная задача")
        self.assertContains(manage_resp, f"{reverse('contest:review_list')}?problem={self.problem.pk}")
        self.assertContains(manage_resp, "Проверить (1)")
        self.assertContains(manage_resp, "Только проверка")
        self.assertNotContains(manage_resp, reverse("contest:problem_edit", args=[self.problem.pk]))

        # На странице задачи кнопки «Редактировать задачу» тоже нет, а проверка доступна.
        detail_resp = self.client.get(reverse("contest:problem_detail", args=[self.problem.pk]))
        self.assertNotContains(detail_resp, reverse("contest:problem_edit", args=[self.problem.pk]))
        self.assertContains(detail_resp, f"{reverse('contest:review_list')}?problem={self.problem.pk}")

        # Редактирование и управление проверяющими закрыты (404).
        edit_url = reverse("contest:problem_edit", args=[self.problem.pk])
        toggle_url = reverse("contest:problem_toggle_reviewer", args=[self.problem.pk])
        self.assertEqual(self.client.get(edit_url).status_code, 404)
        self.assertEqual(self.client.post(edit_url, self._edit_payload(title="Взлом")).status_code, 404)
        self.assertEqual(
            self.client.post(
                toggle_url,
                data=json.dumps({"reviewer_id": self.other_org.pk, "assigned": True}),
                content_type="application/json",
            ).status_code,
            404,
        )
        self.problem.refresh_from_db()
        self.assertEqual(self.problem.title, "Расшаренная задача")
        self.assertEqual(list(self.problem.reviewers.all()), [self.shared_org])

        # Проверка решений доступна.
        self.assertEqual(self.client.get(reverse("contest:review_detail", args=[self.submission.pk])).status_code, 200)

    def test_unshared_organizer_does_not_see_problem_in_manage_but_can_review_on_site(self):
        self.problem.reviewers.add(self.shared_org)

        self.client.force_login(self.other_org)
        manage_resp = self.client.get(reverse("contest:problem_manage"))
        self.assertNotContains(manage_resp, "Расшаренная задача")

        # Багфикс: не-автор не видит ссылку на редактирование на странице задачи.
        detail_resp = self.client.get(reverse("contest:problem_detail", args=[self.problem.pk]))
        self.assertNotContains(detail_resp, reverse("contest:problem_edit", args=[self.problem.pk]))

        # При этом общая очередь /online/review/ остаётся открытой всем организаторам.
        self.assertEqual(self.client.get(reverse("contest:review_list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("contest:review_detail", args=[self.submission.pk])).status_code, 200)

    def test_admin_can_share_on_site_and_in_django_admin(self):
        import json

        # На сайте (мгновенный toggle)
        self.client.force_login(self.admin)
        toggle_url = reverse("contest:problem_toggle_reviewer", args=[self.problem.pk])
        resp = self.client.post(
            toggle_url,
            data=json.dumps({"reviewer_id": self.shared_org.pk, "assigned": True}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(list(self.problem.reviewers.all()), [self.shared_org])

        # В Django-админке
        admin_url = reverse("admin:contest_problem_change", args=[self.problem.pk])
        admin_page = self.client.get(admin_url)
        self.assertEqual(admin_page.status_code, 200)
        self.assertContains(admin_page, "Дополнительные проверяющие")
        changelist = self.client.get(reverse("admin:contest_problem_changelist"))
        self.assertEqual(changelist.status_code, 200)
        self.assertContains(changelist, "Петров Пётр")

    def test_manage_shows_reviewers_column_to_author(self):
        self.problem.reviewers.add(self.shared_org)
        self.client.force_login(self.author)
        resp = self.client.get(reverse("contest:problem_manage"))
        self.assertContains(resp, "Проверяющие")
        self.assertContains(resp, reverse("contest:problem_edit", args=[self.problem.pk]))
        self.assertContains(resp, f"{reverse('contest:review_list')}?problem={self.problem.pk}")

    def test_manage_filters_to_active_season_and_current_online_stage(self):
        now = timezone.now()
        # Очный этап текущего сезона
        offline_stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.OFFLINE, slug="offline-current",
            title="Очный этап", order=1,
            starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=5),
            is_published=True,
        )
        Problem.objects.create(
            stage=offline_stage, number="1.1", title="Очная задача",
            status=Problem.Status.APPROVED, created_by=self.author,
        )
        # Тренировочный этап текущего сезона
        practice_stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.ONLINE, slug="practice-current",
            title="Тренировочный этап", order=99,
            starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=5),
            is_published=True, is_practice=True,
        )
        Problem.objects.create(
            stage=practice_stage, number="0", title="Песочница",
            status=Problem.Status.APPROVED, created_by=self.author,
        )
        # Другой (будущий) онлайн-этап текущего сезона
        future_online = Stage.objects.create(
            season=self.season, kind=Stage.Kind.ONLINE, slug="online-future",
            title="Будущий онлайн-этап", order=2,
            starts_at=now + timedelta(days=30), ends_at=now + timedelta(days=40),
            is_published=True,
        )
        Problem.objects.create(
            stage=future_online, number="1", title="Задача будущего этапа",
            status=Problem.Status.APPROVED, created_by=self.author,
        )
        # Неактивный (прошлый) сезон
        old_season = Season.objects.create(
            year=2025, slug="old-2025", title="Сезон 2025", is_active=False, is_published=True,
        )
        old_online = Stage.objects.create(
            season=old_season, kind=Stage.Kind.ONLINE, slug="online-old",
            title="Старый онлайн-этап", order=1,
            starts_at=now - timedelta(days=365), ends_at=now - timedelta(days=360),
            is_published=True,
        )
        Problem.objects.create(
            stage=old_online, number="1", title="Задача прошлого сезона",
            status=Problem.Status.APPROVED, created_by=self.author,
        )

        for user in (self.author, self.admin):
            with self.subTest(user=user.email):
                self.client.force_login(user)
                resp = self.client.get(reverse("contest:problem_manage"))
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, "Расшаренная задача")
                self.assertNotContains(resp, "Очная задача")
                self.assertNotContains(resp, "Песочница")
                self.assertNotContains(resp, "Задача будущего этапа")
                self.assertNotContains(resp, "Задача прошлого сезона")




