import json
import time
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError, models, transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.accounts.models import User
from apps.core.files import protected_file_response
from apps.core.validators import validate_solution_file
from apps.participation.models import Registration
from apps.seasons.models import Season, Stage

from .export import generate_online_grading_excel
from .forms import GradeForm, ProblemForm, SubmissionForm
from .models import Grade, OnlineStageComment, Problem, ProblemAttachment, Score, Submission, SubmissionFile
from .scoring import (
    format_cell_score,
    format_points,
    is_dash,
)
from .scoring import (
    total as scoring_total,
)


def _online_stage(season):
    """Первый дистанционный отборочный этап для страницы /online/.

    Второй тур (otbor-2, прокторинг на внешней платформе) живёт на своей
    отдельной странице /second/, поэтому /online/ никогда не должен на него
    переключаться — даже после завершения первого отборочного этапа.
    """
    if season is None:
        return None
    base = season.stages.real().filter(kind=Stage.Kind.ONLINE, is_published=True)
    first = base.filter(slug="otbor-1").first()
    if first:
        return first
    local = base.exclude(slug="otbor-2").filter(platform_url="", requires_proctoring=False)
    now = timezone.now()
    return (
        local.filter(starts_at__lte=now).order_by("-starts_at").first()
        or local.order_by("starts_at").first()
    )


def _twin_stage(stage, kind):
    """Тот же тур в другом формате.

    Первый отборочный этап идёт и очно, и дистанционно; это один этап,
    пройти нужно что-то одно. Связь между форматами — общее поле «порядок».
    """
    if not stage:
        return None
    return (stage.season.stages.real()
            .filter(order=stage.order, kind=kind, is_published=True)
            .exclude(pk=stage.pk).first())


def _practice_problem(season):
    """Тренировочная задача из песочницы.

    Нужна, чтобы проверить загрузку решения в любой день, а не только
    когда идёт настоящий тур. Живёт в отдельном этапе с is_practice=True,
    поэтому в списке туров и на схеме не появляется.
    """
    if not season:
        return None
    return (Problem.objects.visible()
            .filter(stage__season=season, stage__is_practice=True)
            .order_by("number").first())


def _email_unconfirmed(user):
    """Участник вошёл, но почту не подтвердил (сессия со времён до проверки).

    Новые участники без подтверждения просто не могут войти (LoginForm).
    """
    return user.is_authenticated and user.is_participant and not user.email_confirmed


ALLOWED_ONLINE_TABS = ("tasks", "manage", "new", "grading")


def problem_list(request):
    """Дистанционный тур: для участников — задачи этапа; для организаторов — вкладки."""
    if _email_unconfirmed(request.user):
        messages.info(request, "Подтвердите почту, чтобы открыть задачи.")
        return redirect("accounts:resend_confirmation")
    season = Season.objects.active()
    stage = _online_stage(season)
    is_manager = request.user.is_authenticated and request.user.is_manager

    tab = request.GET.get("tab", "tasks")
    if not is_manager or tab not in ALLOWED_ONLINE_TABS:
        tab = "tasks"

    context = {
        "season": season,
        "stage": stage,
        "tab": tab,
        "problems": [],
        "practice": None,
        "offline_twin": _twin_stage(stage, Stage.Kind.OFFLINE),
    }

    if tab == "manage":
        context.update(_get_online_manage_context(request, season, stage))
        response = render(request, "contest/problem_list.html", context)
        response["Cache-Control"] = "private, no-store"
        return response

    if tab == "new":
        form = ProblemForm(request.POST or None, request.FILES or None)
        if request.method == "POST" and form.is_valid():
            problem = form.save(commit=False)
            problem.created_by = request.user
            if request.user.is_admin and "approve" in request.POST:
                problem.status = Problem.Status.APPROVED
            elif "submit_for_review" in request.POST:
                problem.status = Problem.Status.PENDING
            else:
                problem.status = Problem.Status.DRAFT
            problem.save()
            new_attachments = form.save_attachments(problem)
            if new_attachments:
                messages.info(request, f"Прикреплено файлов: {len(new_attachments)}.")
            messages.success(request, _status_message(problem))
            return redirect("contest:problem_edit", pk=problem.pk)
        context["form"] = form
        context["is_admin"] = request.user.is_admin
        context["problem"] = None
        response = render(request, "contest/problem_list.html", context)
        response["Cache-Control"] = "private, no-store"
        return response

    if tab == "grading":
        grading_ctx = _get_online_grading_context(request, season, stage)
        context.update(grading_ctx)
        if request.method == "POST":
            saved, has_errors = _save_all_online_scores(request, grading_ctx["submissions_qs"], stage=stage, users_map=grading_ctx["users_map"])
            if saved > 0:
                messages.success(request, f"Сохранено оценок и данных: {saved}.")
            elif not has_errors:
                messages.info(request, "Нет изменений для сохранения.")
            return redirect(request.get_full_path())
        response = render(request, "contest/problem_list.html", context)
        response["Cache-Control"] = "private, no-store"
        return response

    # tab == "tasks"
    problems = (
        list(Problem.objects.visible().filter(stage=stage))
        if stage and request.user.is_authenticated
        else []
    )
    show_results = bool(
        request.user.is_authenticated
        and not is_manager
        and stage
        and stage.results_published
    )
    stage_total = None
    if request.user.is_authenticated and stage:
        subs_qs = Submission.objects.filter(
            user=request.user, problem__stage=stage, is_latest=True
        )
        if show_results:
            subs_qs = subs_qs.select_related("grade")
        latest = {s.problem_id: s for s in subs_qs}

        scores_by_problem = {}
        total_pairs = []
        if show_results:
            scores_by_problem = {
                sc.problem_id: sc
                for sc in Score.objects.filter(
                    registration__user=request.user,
                    problem__stage=stage,
                    is_skipped=False,
                )
            }

        for problem in problems:
            sub = latest.get(problem.pk)
            problem.my_submission = sub
            problem.my_score_display = None
            problem.is_annulled = False
            if show_results:
                grade = getattr(sub, "grade", None) if sub else None
                sc = scores_by_problem.get(problem.pk)
                if grade and grade.status == Grade.Status.ANNULLED:
                    problem.is_annulled = True
                if grade and grade.is_dash:
                    problem.my_score_display = format_cell_score(None, is_dash=True)
                    total_pairs.append((problem, Decimal("0")))
                elif grade and grade.score is not None:
                    problem.my_score_display = format_cell_score(grade.score)
                    total_pairs.append((problem, grade.score))
                elif sc and sc.is_dash:
                    problem.my_score_display = format_cell_score(None, is_dash=True)
                    total_pairs.append((problem, Decimal("0")))
                elif sc and sc.points is not None:
                    problem.my_score_display = format_cell_score(sc.points)
                    total_pairs.append((problem, sc.points))

        if show_results:
            stage_total = scoring_total(total_pairs)

    context["problems"] = problems
    context["show_results"] = show_results
    context["stage_total"] = stage_total
    context["practice"] = _practice_problem(season) if request.user.is_authenticated else None
    return render(request, "contest/problem_list.html", context)


def _problem_page(request, problem, form=None):
    """Страница задачи. Общая для просмотра и для повторного показа формы с ошибкой."""
    user = request.user
    attempts = Submission.objects.none()
    if user.is_authenticated and not user.is_manager:
        attempts = (Submission.objects
                    .filter(user=user, problem=problem)
                    .select_related("problem__stage", "grade")
                    .prefetch_related("files")
                    .order_by("-created_at"))
    attempts = list(attempts)

    can_edit = user.is_authenticated and problem.can_be_edited_by(user)
    can_review = user.is_authenticated and problem.can_be_reviewed_by(user)
    return render(request, "contest/problem_detail.html", {
        "problem": problem, "form": form or SubmissionForm(),
        # Последняя попытка — та, что пойдёт в проверку; остальные
        # показываем свёрнутыми, чтобы участник видел всю историю.
        "last_submission": attempts[0] if attempts else None,
        "earlier_submissions": attempts[1:],
        "can_edit": can_edit,
        "can_review": can_review,
        "submission_count": (Submission.objects.filter(problem=problem, is_latest=True).count()
                             if can_review else 0),
    })


@login_required
def problem_detail(request, pk):
    if _email_unconfirmed(request.user):
        messages.info(request, "Подтвердите почту, чтобы открыть задачи.")
        return redirect("accounts:resend_confirmation")
    # Организатор может открыть любую задачу (включая неодобренные и задачи очного этапа до публикации),
    # чтобы посмотреть, как она будет выглядеть у участников.
    if request.user.is_authenticated and request.user.is_manager:
        problem = get_object_or_404(
            Problem.objects.select_related("stage__season", "created_by").prefetch_related("attachments"),
            pk=pk,
        )
    else:
        problem = get_object_or_404(
            Problem.objects.visible().select_related("stage__season", "created_by").prefetch_related("attachments"),
            pk=pk,
        )
    return _problem_page(request, problem)


@login_required
def submit(request, pk):
    problem = get_object_or_404(Problem.objects.visible(), pk=pk)
    if request.user.is_manager:
        raise PermissionDenied("Организаторы решения не сдают.")
    if not problem.accepts_submissions:
        messages.error(request, "Приём решений по этой задаче закрыт.")
        return redirect("contest:problem_detail", pk=pk)
    # Тренировочная задача открыта всем: она для проверки загрузки, а не
    # для участия. Настоящие — после анкеты и согласия на обработку ПД.
    if not problem.stage.is_practice and not request.user.can_participate:
        messages.error(request, "Чтобы сдавать решения, заполните анкету и загрузите "
                                "согласие на обработку персональных данных.")
        return redirect("accounts:profile")

    form = SubmissionForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        files = form.cleaned_data["files"]
        try:
            if len(files) > settings.MAX_FILES_PER_SUBMISSION:
                raise ValidationError(
                    f"Не больше {settings.MAX_FILES_PER_SUBMISSION} файлов за раз. "
                    "Соберите страницы в один PDF или .zip."
                )
            for f in files:
                validate_solution_file(f)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            return _problem_page(request, problem, form)

        with transaction.atomic():
            # Блокируем строку участника до конца транзакции: двойное
            # нажатие «Отправить» даёт две попытки строго по очереди, и
            # «последней» остаётся ровно одна.
            User.objects.select_for_update().filter(pk=request.user.pk).first()
            # Предел попыток — защита диска: без него один человек может
            # загружать по 100 МБ, пока место на сервере не кончится.
            attempts = Submission.objects.filter(user=request.user, problem=problem).count()
            if attempts >= settings.MAX_ATTEMPTS_PER_PROBLEM:
                messages.error(
                    request,
                    f"По этой задаче уже {attempts} попыток — это предел. "
                    "Если нужно заменить решение, напишите организаторам.",
                )
                return redirect(reverse("contest:problem_detail", args=[pk]) + "#my-solution")
            submission = form.save(commit=False)
            submission.user = request.user
            submission.problem = problem
            submission.save()
            SubmissionFile.objects.bulk_create(
                [SubmissionFile(submission=submission, file=f, original_name=Path(f.name).name[:255])
                 for f in files]
            )
        messages.success(request, "Решение принято. Можно загрузить новую версию до дедлайна.")
        # Сразу к карточке с только что загруженным решением.
        return redirect(reverse("contest:problem_detail", args=[pk]) + "#my-solution")

    return _problem_page(request, problem, form)


@login_required
def submission_file(request, pk):
    """Файл решения — только автору и проверяющим этой задачи.

    Решения лежат вне открытого /media/: иначе любой, кто угадал путь,
    скачал бы чужую работу. Сам файл в проде отдаёт nginx
    (X-Accel-Redirect), Django лишь проверяет права — так большие
    сканы не держат воркер gunicorn.
    """
    sf = get_object_or_404(
        SubmissionFile.objects.select_related("submission__problem"), pk=pk
    )
    if not sf.submission.can_be_viewed_by(request.user):
        # 404, а не 403: не подтверждаем, что такой файл вообще есть.
        raise Http404
    return protected_file_response(request, sf.file, sf.filename)


@login_required
def my_submissions(request):
    """Что участник сдал и что получил.

    Баллы показываем только по этапам с опубликованными результатами:
    пока ведомость заполняется, оценки не должны утекать участникам.
    """
    subs = (Submission.objects
            .filter(user=request.user, is_latest=True)
            .select_related("problem", "problem__stage", "grade")
            .prefetch_related("files"))

    scores = []
    stage_results = []
    qualifying_notes = []
    season = Season.objects.active()
    if season:
        scores = list(Score.objects
                      .filter(registration__user=request.user,
                              problem__stage__results_published=True,
                              is_skipped=False)
                      .select_related("problem", "problem__stage", "venue")
                      .order_by("problem__stage__order", "problem__stage_id", "problem__number"))

        stages_map = {}
        for s in scores:
            st = s.problem.stage
            if st.pk not in stages_map:
                stages_map[st.pk] = {
                    "stage": st,
                    "scores": [],
                    "venue": s.venue,
                }
            stages_map[st.pk]["scores"].append(s)
            if s.venue and not stages_map[st.pk]["venue"]:
                stages_map[st.pk]["venue"] = s.venue

        from apps.participation.models import VenueBooking
        user_bookings = {
            b.stage_id: b
            for b in VenueBooking.objects.filter(
                registration__user=request.user,
            ).select_related("venue")
        }

        for item in stages_map.values():
            item["total"] = scoring_total((s.problem, s.points) for s in item["scores"])
            item["has_mixed_venues"] = len({s.venue_id for s in item["scores"]}) > 1
            b = user_bookings.get(item["stage"].pk)
            if b:
                if not item["venue"]:
                    item["venue"] = b.venue
                if b.work_scan and item["stage"].results_published:
                    item["work_scan_url"] = b.get_scan_url()
            stage_results.append(item)

        # Выявляем этапы с одинаковым порядком (например, очный и онлайн отборы одного тура)
        by_order = {}
        for item in stage_results:
            by_order.setdefault(item["stage"].order, []).append(item)

        for items in by_order.values():
            if len(items) > 1:
                max_total = max(x["total"] for x in items)
                best_items = [x for x in items if x["total"] == max_total]
                for item in items:
                    item["is_twin"] = True
                    item["is_best_twin"] = (item in best_items)
                stages_titles = " и ".join(f"«{x['stage'].title}»" for x in items)
                best_val = max_total
                best_val_str = f"{best_val:.2f}".rstrip("0").rstrip(".") if "." in f"{best_val}" else f"{best_val}"
                qualifying_notes.append(
                    f"{stages_titles} — равнозначные форматы одного этапа. "
                    f"В зачёт отбора идёт лучший результат: {best_val_str} б. ({best_items[0]['stage'].title})."
                )

    annulled_problem_ids = set(
        Submission.objects.filter(
            user=request.user,
            is_latest=True,
            problem__stage__results_published=True,
            grade__status=Grade.Status.ANNULLED,
        ).values_list("problem_id", flat=True)
    )

    return render(request, "contest/my_submissions.html", {
        "submissions": subs,
        "scores": scores,
        "stage_results": stage_results,
        "qualifying_notes": qualifying_notes,
        "annulled_problem_ids": annulled_problem_ids,
        "total": scoring_total((s.problem, s.points) for s in scores) if scores else 0,
    })


# --- Проверка решений -------------------------------------------------------
#
# Организатор — это и проверяющий, и хозяин площадки: отдельной роли «жюри»
# нет. Поэтому проверка живёт на сайте, а не только в админке: чтобы
# посмотреть решения, человеку не нужен доступ в /admin/.


def _require_reviewer(user):
    if not user.can_review:
        raise PermissionDenied("Проверять решения могут только организаторы.")


_format_points = format_points
_format_cell_score = format_cell_score


def _retry_on_db_lock(func, max_attempts=4):
    """Повторяет операцию при временной блокировке SQLite базы данных."""
    for attempt in range(max_attempts):
        try:
            return func()
        except OperationalError as exc:
            if "locked" in str(exc).lower() and attempt < max_attempts - 1:
                time.sleep(0.15 * (attempt + 1))
            else:
                raise


def _get_online_manage_context(request, season, stage):
    """Контекст вкладки «Мои задачи» текущего сезона и текущего онлайн-этапа."""
    if season and stage:
        problems_qs = (
            Problem.objects.editable_by(request.user)
            .filter(stage__season=season, stage=stage)
            .select_related("stage", "created_by")
            .annotate(submission_count=models.Count("submissions", filter=models.Q(submissions__is_latest=True)))
        )
        problems = sorted(problems_qs, key=lambda p: p.sort_key)
    else:
        problems = []
    for p in problems:
        p.can_edit = p.can_be_edited_by(request.user)
    return {
        "manage_problems": problems,
        "pending_count": sum(1 for p in problems if p.status == Problem.Status.PENDING),
    }


def _get_online_grading_context(request, season, stage):
    """Контекст общей ведомости проверки дистанционного тура (и её XLSX-выгрузки)."""
    if stage:
        all_problems = list(stage.problems.filter(status=Problem.Status.APPROVED))
    else:
        all_problems = []
    all_problems.sort(key=lambda p: p.sort_key)
    for p in all_problems:
        p.max_score_plain = _format_points(p.max_score) if p.max_score is not None else ""

    selected_problem_id = request.GET.get("problem", "").strip()
    if selected_problem_id and selected_problem_id.isdigit():
        pid = int(selected_problem_id)
        displayed_problems = [p for p in all_problems if p.pk == pid]
        if not displayed_problems:
            displayed_problems = all_problems
            selected_problem_id = ""
    else:
        displayed_problems = all_problems
        selected_problem_id = ""

    status_filter = request.GET.get("status", "all").strip()
    if status_filter not in ("all", "todo", "graded"):
        status_filter = "all"
    search_query = request.GET.get("q", "").strip()

    submissions_qs = (
        Submission.objects.filter(is_latest=True, problem__in=displayed_problems)
        .select_related("problem", "problem__stage", "problem__stage__season", "user", "user__profile", "grade")
        .order_by("created_at")
    )

    user_submissions = {}
    users_map = {}
    for sub in submissions_qs:
        if sub.user_id not in user_submissions:
            user_submissions[sub.user_id] = {}
            users_map[sub.user_id] = sub.user
        user_submissions[sub.user_id][sub.problem_id] = sub

    comments_map = {}
    if stage and users_map:
        comments_map = {
            c.user_id: c.comment
            for c in OnlineStageComment.objects.filter(stage=stage, user_id__in=users_map.keys())
        }

    rows = []
    todo_count = 0
    for user_id, user in users_map.items():
        user_subs = user_submissions[user_id]
        profile = getattr(user, "profile", None)
        full_name = profile.full_name if profile and profile.full_name else user.email

        if search_query:
            q_lower = search_query.lower()
            if q_lower not in full_name.lower() and q_lower not in user.email.lower():
                continue

        has_todo = any(
            not hasattr(s, "grade") or s.grade.status not in (Grade.Status.GRADED, Grade.Status.ANNULLED)
            for s in user_subs.values()
        )
        if has_todo:
            todo_count += 1

        if status_filter == "todo" and not has_todo:
            continue
        if status_filter == "graded" and has_todo:
            continue

        cells = []
        row_total = Decimal("0")
        for p in displayed_problems:
            sub = user_subs.get(p.pk)
            grade = getattr(sub, "grade", None) if sub else None
            score = grade.score if grade and grade.score is not None else None
            if score is not None:
                row_total += score
            score_str = _format_cell_score(score, is_dash=bool(grade and grade.is_dash))
            cells.append({
                "problem": p,
                "submission": sub,
                "grade": grade,
                "score_str": score_str,
                "status": grade.status if grade else Grade.Status.NEW,
            })

        rows.append({
            "user": user,
            "full_name": full_name,
            "cells": cells,
            "total": _format_points(row_total),
            "comment": comments_map.get(user_id, ""),
        })

    rows.sort(key=lambda r: (r["full_name"].lower(), r["user"].email.lower()))

    return {
        "all_problems": all_problems,
        "displayed_problems": displayed_problems,
        "selected_problem": selected_problem_id,
        "status": status_filter,
        "search_query": search_query,
        "rows": rows,
        "todo_count": todo_count,
        "submissions_qs": submissions_qs,
        "users_map": users_map,
    }


def _apply_grade_value(user, sub, raw_score):
    """Сохраняет или очищает Grade и синхронизирует Score. Возвращает (grade, error_msg)."""
    grade = getattr(sub, "grade", None)
    raw = str(raw_score if raw_score is not None else "").strip()

    if raw == "":
        def _clear():
            if grade:
                grade.score = None
                grade.is_dash = False
                grade.status = Grade.Status.NEW
                grade.save()
            Score.objects.filter(registration__user=sub.user, problem=sub.problem).delete()

        _retry_on_db_lock(_clear)
        return grade, None

    if is_dash(raw):
        points = Decimal("0")
        dash_flag = True
    else:
        try:
            points = Decimal(raw.replace(",", "."))
        except InvalidOperation:
            return grade, "Некорректное число."
        if points < 0:
            return grade, "Балл не может быть отрицательным."
        if sub.problem.max_score is not None and points > sub.problem.max_score:
            max_str = _format_points(sub.problem.max_score)
            return grade, f"Балл не может превышать максимум за задачу ({max_str})."
        dash_flag = False

    def _save():
        nonlocal grade
        if not grade:
            grade, _ = Grade.objects.get_or_create(submission=sub)
        grade.score = points
        grade.is_dash = dash_flag
        grade.reviewer = user
        grade.status = Grade.Status.GRADED
        grade.save()

        reg, _ = Registration.objects.get_or_create(
            user=sub.user, season=sub.problem.stage.season
        )
        Score.objects.update_or_create(
            registration=reg,
            problem=sub.problem,
            defaults={
                "points": points,
                "is_dash": dash_flag,
                "entered_by": user,
                "is_skipped": False,
            },
        )

    _retry_on_db_lock(_save)
    return grade, None


def _save_all_online_scores(request, submissions_qs, stage=None, users_map=None):
    """Fallback-сохранение всей матрицы оценок и комментариев без JavaScript."""
    saved = 0
    has_errors = False
    for sub in submissions_qs:
        raw = request.POST.get(f"score_{sub.pk}")
        if raw is None:
            continue
        raw_stripped = raw.strip()
        grade = getattr(sub, "grade", None)
        if raw_stripped == "" and (not grade or (grade.score is None and not grade.is_dash)):
            continue
        _, error_msg = _apply_grade_value(request.user, sub, raw)
        if error_msg:
            messages.error(request, f"Задача {sub.problem.number}: {error_msg}")
            has_errors = True
        else:
            saved += 1

    if stage and users_map:
        for user_id in users_map:
            raw_comment = request.POST.get(f"comment_{user_id}")
            if raw_comment is None:
                continue
            existing = OnlineStageComment.objects.filter(user_id=user_id, stage=stage).first()
            if existing is None and raw_comment == "":
                continue
            if existing is not None and existing.comment == raw_comment:
                continue
            _retry_on_db_lock(
                lambda uid=user_id, txt=raw_comment: OnlineStageComment.objects.update_or_create(
                    user_id=uid,
                    stage=stage,
                    defaults={"comment": txt, "updated_by": request.user},
                )
            )
            saved += 1

    return saved, has_errors


@login_required
def online_grading_export(request):
    """Выгрузка отфильтрованной ведомости дистанционного этапа в Excel (.xlsx)."""
    _require_reviewer(request.user)
    season = Season.objects.active()
    stage = _online_stage(season)
    if not stage:
        raise Http404("Дистанционный тур не найден.")

    ctx = _get_online_grading_context(request, season, stage)
    content = generate_online_grading_excel(stage, ctx["rows"], ctx["displayed_problems"])

    today_str = date.today().strftime("%Y-%m-%d")
    filename = f"vedomost_online_tur_{today_str}.xlsx"
    response = HttpResponse(
        content,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_POST
@login_required
def review_save_grade(request):
    """AJAX-сохранение балла за дистанционную задачу."""
    _require_reviewer(request.user)

    if request.content_type == "application/json":
        try:
            data = json.loads(request.body)
        except (TypeError, ValueError):
            return JsonResponse({"error": "Некорректный JSON."}, status=400)
        if not isinstance(data, dict):
            return JsonResponse({"error": "Некорректный JSON."}, status=400)
    else:
        data = request.POST

    submission_id = data.get("submission_id")
    if not submission_id:
        return JsonResponse({"error": "No submission_id"}, status=400)

    sub = get_object_or_404(
        Submission.objects.select_related("problem__stage__season", "user"),
        pk=submission_id,
    )
    if not sub.problem.can_be_reviewed_by(request.user):
        return JsonResponse({"error": "Нет доступа к проверке этой задачи."}, status=403)

    grade, error_msg = _apply_grade_value(request.user, sub, data.get("score"))
    if error_msg:
        resp = JsonResponse({"error": error_msg}, status=400)
        resp["Cache-Control"] = "private, no-store"
        return resp

    stage_scores = Score.objects.filter(
        registration__user=sub.user, problem__stage=sub.problem.stage
    )
    total = sum((s.points for s in stage_scores if s.points is not None), Decimal("0"))
    todo_count = (
        Submission.objects.filter(
            is_latest=True,
            problem__stage=sub.problem.stage,
            problem__status=Problem.Status.APPROVED,
        )
        .filter(
            models.Q(grade__isnull=True)
            | ~models.Q(grade__status__in=(Grade.Status.GRADED, Grade.Status.ANNULLED))
        )
        .values("user_id")
        .distinct()
        .count()
    )

    resp = JsonResponse({
        "status": "ok",
        "submission_id": sub.pk,
        "total": _format_points(total),
        "grade_status": grade.status if grade else Grade.Status.NEW,
        "todo_count": todo_count,
    })
    resp["Cache-Control"] = "private, no-store"
    return resp


@require_POST
@login_required
def review_save_comment(request):
    """AJAX-сохранение служебного комментария организаторов по участнику (не виден участнику)."""
    _require_reviewer(request.user)

    if request.content_type == "application/json":
        try:
            data = json.loads(request.body)
        except (TypeError, ValueError):
            return JsonResponse({"error": "Некорректный JSON."}, status=400)
        if not isinstance(data, dict):
            return JsonResponse({"error": "Некорректный JSON."}, status=400)
    else:
        data = request.POST

    raw_user_id = data.get("user_id")
    try:
        user_id = int(raw_user_id)
    except (TypeError, ValueError):
        return JsonResponse({"error": "Некорректный user_id."}, status=400)

    season = Season.objects.active()
    stage = _online_stage(season)
    if not stage:
        return JsonResponse({"error": "Дистанционный тур не найден."}, status=404)

    participant = get_object_or_404(User, pk=user_id)
    comment_text = str(data.get("comment") if data.get("comment") is not None else "")

    _retry_on_db_lock(
        lambda: OnlineStageComment.objects.update_or_create(
            user=participant,
            stage=stage,
            defaults={"comment": comment_text, "updated_by": request.user},
        )
    )

    resp = JsonResponse({"status": "ok", "user_id": participant.pk, "comment": comment_text})
    resp["Cache-Control"] = "private, no-store"
    return resp


@login_required
def review_detail(request, pk):
    """Одно решение: файлы рядом с формой оценки, без похода в админку."""
    _require_reviewer(request.user)

    submission = get_object_or_404(
        Submission.objects.select_related("problem", "user", "user__profile"), pk=pk
    )
    if not submission.problem.can_be_reviewed_by(request.user):
        raise PermissionDenied("Вы не назначены проверяющим по этой задаче.")
    grade = getattr(submission, "grade", None)
    form = GradeForm(request.POST or None, instance=grade,
                     max_score=submission.problem.max_score)

    if request.method == "POST" and form.is_valid():
        grade = form.save(commit=False)
        grade.submission = submission
        grade.reviewer = request.user
        grade.save()
        if submission.problem.stage and submission.problem.stage.season:
            reg, _ = Registration.objects.get_or_create(
                user=submission.user, season=submission.problem.stage.season
            )
            if grade.score is not None:
                Score.objects.update_or_create(
                    registration=reg,
                    problem=submission.problem,
                    defaults={
                        "points": grade.score,
                        "is_dash": grade.is_dash,
                        "entered_by": request.user,
                        "is_skipped": False,
                    },
                )
            else:
                Score.objects.filter(
                    registration=reg, problem=submission.problem
                ).delete()
        messages.success(request, "Оценка сохранена.")
        # Возвращаем в очередь с теми же фильтрами, чтобы проверять подряд.
        return redirect(_safe_back(request, request.POST.get("back")))

    response = render(request, "contest/review_detail.html", {
        "submission": submission, "form": form, "grade": grade,
        "back": _safe_back(request, request.GET.get("back")),
        "history": (Submission.objects
                    .filter(user=submission.user, problem=submission.problem)
                    .exclude(pk=submission.pk)
                    .order_by("-created_at")),
    })
    response["Cache-Control"] = "private, no-store"
    return response


def _safe_back(request, url):
    """Адрес «вернуться в очередь» — только вкладка проверки на нашем сайте.

    Он приходит в ссылке (?back=…), и подставить туда можно что угодно:
    чужой сайт или javascript:. Всё, что не ведёт на /online/?tab=grading,
    заменяем на саму вкладку проверки.
    """
    base = reverse("contest:problem_list")
    fallback = f"{base}?tab=grading"
    if not url or not url_has_allowed_host_and_scheme(
        url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return fallback
    parsed = urlparse(url)
    if parsed.path != base:
        return fallback
    params = parse_qs(parsed.query)
    if params.get("tab") != ["grading"]:
        return fallback
    return url


# --- Задачи: заводит организатор, одобряет администратор --------------------


@login_required
def problem_edit(request, pk):
    """Правка задачи автором или администратором.

    Администратор здесь же одобряет задачу или возвращает её автору
    с комментарием — без похода в Django-админку.
    """
    _require_reviewer(request.user)
    problem = get_object_or_404(
        Problem.objects.editable_by(request.user).prefetch_related("attachments"), pk=pk
    )
    form = ProblemForm(request.POST or None, request.FILES or None, instance=problem)
    is_admin = request.user.is_admin

    if request.method == "POST" and form.is_valid():
        problem = form.save(commit=False)
        comment = request.POST.get("moderation_comment", "").strip()
        if is_admin and "approve" in request.POST:
            problem.status = Problem.Status.APPROVED
            problem.moderation_comment = ""
        elif is_admin and "reject" in request.POST:
            if not comment:
                messages.error(request, "Напишите автору, что исправить: без комментария отклонить нельзя.")
                return render(request, "contest/problem_form.html",
                              {"form": form, "problem": problem, "is_admin": is_admin})
            problem.status = Problem.Status.REJECTED
            problem.moderation_comment = comment
        elif "submit_for_review" in request.POST:
            problem.status = Problem.Status.PENDING
        elif problem.status == Problem.Status.REJECTED:
            # Правка отклонённой задачи возвращает её в черновики:
            # иначе она так и останется помеченной как отклонённая.
            problem.status = Problem.Status.DRAFT
        problem.save()

        # Обработка удаления отмеченных файлов
        delete_ids = request.POST.getlist("delete_attachments")
        if delete_ids:
            deleted_count = 0
            for att in problem.attachments.filter(pk__in=delete_ids):
                att.delete()
                deleted_count += 1
            if deleted_count > 0:
                messages.info(request, f"Удалено файлов: {deleted_count}.")

        new_attachments = form.save_attachments(problem)
        if new_attachments:
            messages.info(request, f"Добавлено новых файлов: {len(new_attachments)}.")

        messages.success(request, _status_message(problem))
        return redirect("contest:problem_edit", pk=problem.pk)

    return render(request, "contest/problem_form.html",
                  {"form": form, "problem": problem, "is_admin": is_admin})


@require_POST
@login_required
def problem_attachment_delete(request, problem_pk, attachment_pk):
    """Удаление одного прикреплённого файла задачи организатором."""
    _require_reviewer(request.user)
    problem = get_object_or_404(Problem.objects.editable_by(request.user), pk=problem_pk)
    attachment = get_object_or_404(problem.attachments, pk=attachment_pk)
    name = attachment.filename
    attachment.delete()
    messages.success(request, f"Файл «{name}» удалён.")
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"status": "ok"})
    return redirect("contest:problem_edit", pk=problem.pk)


def _status_message(problem):
    if problem.status == Problem.Status.APPROVED:
        if problem.stage.starts_at > timezone.now():
            return (f"Задача одобрена. Участники увидят её, когда начнётся этап — "
                    f"{timezone.localtime(problem.stage.starts_at):%d.%m.%Y}.")
        return "Задача одобрена и видна участникам."
    if problem.status == Problem.Status.PENDING:
        return "Задача отправлена на одобрение администратору."
    if problem.status == Problem.Status.REJECTED:
        return "Задача возвращена автору с комментарием."
    return "Задача сохранена как черновик. Участники её пока не видят."
