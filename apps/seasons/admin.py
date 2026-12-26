import json

from django.contrib import admin, messages

from apps.participation.models import (
    get_offline_scan_path_limits,
    predict_offline_scan_path_length,
)

from .models import Season, Stage

DEFAULT_STAGE_SLUG_FOR_PREDICT = "ochny"


def _scan_path_warning_text(season_slug: str, stage_slug: str, stage_label: str | None = None) -> str | None:
    limit, overhead = get_offline_scan_path_limits()
    predicted = predict_offline_scan_path_length(season_slug, stage_slug)
    if predicted <= limit:
        return None
    max_sum = limit - overhead
    target = f"этапа «{stage_label}»" if stage_label else f"slug этапа «{stage_slug}»"
    return (
        f"Внимание: для {target} расчётная длина пути скана очной работы "
        f"({predicted} симв., с запасом под 6-значный user_id) превышает лимит {limit} симв. "
        f"Сократите slug сезона («{season_slug}») или этапа («{stage_slug}»), "
        f"чтобы их сумма не превышала {max_sum} симв."
    )


class StageInline(admin.TabularInline):
    model = Stage
    extra = 0
    fields = ("order", "kind", "title", "slug", "starts_at", "ends_at", "is_published")
    ordering = ("order",)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "slug" and formfield:
            limit, overhead = get_offline_scan_path_limits()
            formfield.widget.attrs.update({
                "data-scan-role": "stage-inline",
                "data-scan-path-limit": str(limit),
                "data-scan-path-overhead": str(overhead),
            })
        return formfield


@admin.register(Season)
class SeasonAdmin(admin.ModelAdmin):
    list_display = ("title", "year", "is_active", "is_published")
    list_editable = ("is_active", "is_published")
    list_filter = ("is_active", "is_published")
    prepopulated_fields = {"slug": ("title",)}
    inlines = [StageInline]

    class Media:
        js = ("js/admin_slug_length_warning.js",)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "slug" and formfield:
            limit, overhead = get_offline_scan_path_limits()
            max_sum = limit - overhead
            formfield.widget.attrs.update({
                "data-scan-role": "season",
                "data-scan-path-limit": str(limit),
                "data-scan-path-overhead": str(overhead),
                "data-default-stage-slug": DEFAULT_STAGE_SLUG_FOR_PREDICT,
            })
            base_help = formfield.help_text or ""
            hint = f"Сумма длин slug сезона и этапа не должна превышать {max_sum} симв. (лимит пути скана — {limit})."
            formfield.help_text = f"{base_help} {hint}".strip()
        return formfield

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        season = form.instance
        stages = list(season.stages.all())
        if not stages:
            warning = _scan_path_warning_text(season.slug, DEFAULT_STAGE_SLUG_FOR_PREDICT)
            if warning:
                self.message_user(request, warning, level=messages.WARNING)
            return
        for stage in stages:
            warning = _scan_path_warning_text(season.slug, stage.slug, stage_label=stage.title)
            if warning:
                self.message_user(request, warning, level=messages.WARNING)


@admin.register(Stage)
class StageAdmin(admin.ModelAdmin):
    """
    Этапы сезона. Даты правятся здесь, а не в коде.

    Начало ставьте на 00:00:00, дедлайн — на 23:59:59: «по 15 января»
    должно означать весь день 15 января, а не ноль часов, когда приём
    на самом деле уже закрыт.
    """

    list_display = ("title", "season", "order", "kind", "starts_at", "ends_at",
                    "is_practice", "is_published")
    list_filter = ("season", "kind", "is_published", "is_practice")
    list_editable = ("order", "is_practice", "is_published")
    date_hierarchy = "starts_at"

    class Media:
        js = ("js/admin_slug_length_warning.js",)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "slug" and formfield:
            limit, overhead = get_offline_scan_path_limits()
            max_sum = limit - overhead
            season_slugs = {
                str(s_id): s_slug
                for s_id, s_slug in Season.objects.values_list("pk", "slug")
            }
            formfield.widget.attrs.update({
                "data-scan-role": "stage",
                "data-scan-path-limit": str(limit),
                "data-scan-path-overhead": str(overhead),
                "data-season-slugs": json.dumps(season_slugs),
            })
            formfield.help_text = (
                f"Сумма длин slug сезона и этапа не должна превышать {max_sum} симв. "
                f"(лимит пути скана — {limit})."
            )
        return formfield

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        warning = _scan_path_warning_text(obj.season.slug, obj.slug, stage_label=obj.title)
        if warning:
            self.message_user(request, warning, level=messages.WARNING)



