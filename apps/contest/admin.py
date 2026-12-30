from django.contrib import admin
from django.utils.html import format_html

from .models import Grade, Problem, ProblemAttachment, Score, Submission, SubmissionFile


class AttachmentInline(admin.TabularInline):
    model = ProblemAttachment
    extra = 1
    fields = ("file", "title", "original_name")
    readonly_fields = ("original_name",)


@admin.register(Problem)
class ProblemAdmin(admin.ModelAdmin):
    """
    Одобрение задач и назначение проверяющих.

    Задачу заводит организатор и отправляет на одобрение; участники видят
    её только после статуса «Одобрена». Автор или администратор может
    открыть доступ к проверке задачи другим организаторам («Мои задачи»).
    """

    list_display = ("number", "title", "stage", "status", "created_by", "reviewers_display")
    list_filter = ("stage__season", "stage", "status")
    search_fields = ("title",)
    autocomplete_fields = ("created_by",)
    filter_horizontal = ("reviewers",)
    inlines = [AttachmentInline]
    actions = ["approve", "reject"]

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("reviewers", "reviewers__organizer_profile")

    @admin.display(description="проверяющие")
    def reviewers_display(self, obj):
        items = list(obj.reviewers.all())
        if not items:
            return "—"
        names = []
        for u in items:
            profile = getattr(u, "organizer_profile", None)
            names.append(profile.full_name if profile and profile.full_name else u.email)
        return ", ".join(names)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "created_by":
            from apps.accounts.models import User
            kwargs["queryset"] = User.objects.filter(role__in=[User.Role.ORGANIZER, User.Role.ADMIN])
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "reviewers":
            from apps.accounts.models import User
            kwargs["queryset"] = User.objects.filter(role=User.Role.ORGANIZER).select_related("organizer_profile")
        return super().formfield_for_manytomany(db_field, request, **kwargs)


    @admin.action(description="Одобрить выбранные задачи")
    def approve(self, request, queryset):
        updated = queryset.update(status=Problem.Status.APPROVED)
        self.message_user(request, f"Одобрено задач: {updated}. Участники их увидят.")

    @admin.action(description="Отклонить выбранные задачи")
    def reject(self, request, queryset):
        updated = queryset.update(status=Problem.Status.REJECTED)
        self.message_user(request, f"Отклонено задач: {updated}. Впишите комментарий автору.")


class SubmissionFileInline(admin.TabularInline):
    model = SubmissionFile
    extra = 0
    fields = ("download",)
    readonly_fields = ("download",)

    # Прямой адрес /media/solutions/ на сервере закрыт — ссылка ведёт
    # через проверку прав, как и на сайте.
    @admin.display(description="файл")
    def download(self, obj):
        if not obj.pk:
            return "—"
        return format_html('<a href="{}">{}</a>', obj.get_absolute_url(), obj.filename)


class GradeInline(admin.StackedInline):
    model = Grade
    extra = 0


@admin.register(Submission)
class SubmissionAdmin(admin.ModelAdmin):
    """Рабочее место проверяющего: фильтр «не проверено» + переход по задачам."""

    list_display = ("problem", "user", "created_at", "is_late", "is_latest", "grade_status", "grade_score")
    list_filter = ("problem__stage", "problem", "is_latest", "is_late", "grade__status")
    search_fields = ("user__email", "user__profile__last_name")
    readonly_fields = ("user", "problem", "created_at", "is_late")
    inlines = [SubmissionFileInline, GradeInline]
    date_hierarchy = "created_at"

    @admin.display(description="статус проверки")
    def grade_status(self, obj):
        return getattr(obj, "grade", None) and obj.grade.get_status_display() or "не проверено"

    @admin.display(description="балл")
    def grade_score(self, obj):
        return getattr(obj, "grade", None) and obj.grade.score


@admin.register(Grade)
class GradeAdmin(admin.ModelAdmin):
    list_display = ("submission", "score", "is_dash", "status", "reviewer")
    list_filter = ("status", "is_dash", "reviewer", "submission__problem")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "reviewer":
            from apps.accounts.models import User
            kwargs["queryset"] = User.objects.exclude(role=User.Role.PARTICIPANT)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(Score)
class ScoreAdmin(admin.ModelAdmin):
    """Баллы, внесённые с очных площадок и по итогам проверки."""

    list_display = ("registration", "problem", "points", "is_dash", "is_skipped", "venue", "entered_by")
    list_filter = ("problem__stage", "is_dash", "is_skipped", "venue", "problem")
    search_fields = ("registration__user__email", "registration__user__profile__last_name")
    list_select_related = ("registration__user", "problem", "venue")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "entered_by":
            from apps.accounts.models import User
            kwargs["queryset"] = User.objects.exclude(role=User.Role.PARTICIPANT)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)
