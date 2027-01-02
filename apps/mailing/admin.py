from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import admin, messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.html import format_html

from apps.contest.scoring import format_points
from apps.core.plural import plural_ru
from apps.seasons.models import Season

from .models import Delivery, Newsletter
from .services import queue_newsletter, render_body


class NewsletterAdminForm(forms.ModelForm):
    class Meta:
        model = Newsletter
        fields = ("subject", "body", "audience", "season", "venue", "offline_min_score", "online_min_score")
        widgets = {
            "offline_min_score": forms.NumberInput(attrs={"min": "0", "step": "any", "placeholder": "не учитывать"}),
            "online_min_score": forms.NumberInput(attrs={"min": "0", "step": "any", "placeholder": "не учитывать"}),
        }

    def clean(self):
        cleaned_data = super().clean()
        audience = cleaned_data.get("audience")
        venue = cleaned_data.get("venue")
        season = cleaned_data.get("season")
        offline_min = cleaned_data.get("offline_min_score")
        online_min = cleaned_data.get("online_min_score")

        venue_audiences = (
            Newsletter.Audience.VENUE_PARTICIPANTS,
            Newsletter.Audience.VENUE_ORGANIZERS,
        )
        season_audiences = (
            Newsletter.Audience.SEASON_PARTICIPANTS,
            Newsletter.Audience.SEASON_SUBMITTED,
            Newsletter.Audience.SEASON_NOT_SUBMITTED,
            Newsletter.Audience.VENUE_BOOKED,
            Newsletter.Audience.VENUE_NOT_BOOKED,
        )

        if audience in venue_audiences:
            if not venue:
                self.add_error("venue", "Для этой аудитории необходимо выбрать площадку.")
            cleaned_data["season"] = None
            cleaned_data["offline_min_score"] = None
            cleaned_data["online_min_score"] = None
        elif audience == Newsletter.Audience.QUALIFYING_THRESHOLD:
            if not season:
                self.add_error("season", "Для этой аудитории необходимо выбрать сезон.")
            if offline_min is None and online_min is None:
                self.add_error(
                    "offline_min_score",
                    "Укажите порог хотя бы для одного этапа (очного или дистанционного).",
                )
            if offline_min is not None and offline_min < 0:
                self.add_error("offline_min_score", "Порог не может быть отрицательным.")
            if online_min is not None and online_min < 0:
                self.add_error("online_min_score", "Порог не может быть отрицательным.")
            cleaned_data["venue"] = None
        elif audience in season_audiences:
            if not season:
                self.add_error("season", "Для этой аудитории необходимо выбрать сезон.")
            cleaned_data["venue"] = None
            cleaned_data["offline_min_score"] = None
            cleaned_data["online_min_score"] = None
        else:
            cleaned_data["season"] = None
            cleaned_data["venue"] = None
            cleaned_data["offline_min_score"] = None
            cleaned_data["online_min_score"] = None

        return cleaned_data


class DeliveryInline(admin.TabularInline):
    model = Delivery
    extra = 0
    can_delete = False
    fields = ("email", "status", "sent_at", "error")
    readonly_fields = fields
    max_num = 0  # показываем уже созданные, вручную не добавляем

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Newsletter)
class NewsletterAdmin(admin.ModelAdmin):
    """
    Рассылка участникам.

    Кнопка «Отправить рассылку» есть на странице каждой рассылки.
    По ней открывается подтверждение с числом получателей — так нельзя
    случайно разослать письмо тысяче школьников одним кликом.
    """

    form = NewsletterAdminForm
    list_display = ("subject", "audience", "season", "venue", "status", "progress", "created_at")
    list_filter = ("status", "audience", "season", "venue")
    search_fields = ("subject", "body")
    readonly_fields = ("status", "created_by", "queued_at", "finished_at",
                       "last_error", "progress", "recipients_preview")
    inlines = [DeliveryInline]

    fieldsets = (
        ("Письмо", {"fields": ("subject", "body")}),
        ("Кому", {"fields": ("audience", "season", "venue", "offline_min_score", "online_min_score", "recipients_preview")}),
        ("Отправка", {"fields": ("status", "progress", "queued_at", "finished_at", "last_error")}),
    )

    @admin.display(description="получатели")
    def recipients_preview(self, obj):
        if not obj or not obj.pk:
            return format_html('<span id="newsletter-recipients-preview">{}</span>', "Заполните параметры, чтобы посчитать получателей.")
        if obj.audience == Newsletter.Audience.QUALIFYING_THRESHOLD:
            if not obj.season:
                return format_html(
                    '<span id="newsletter-recipients-preview"><strong style="color:#b3261e">0 получателей.</strong> Выберите сезон.</span>'
                )
            if obj.offline_min_score is None and obj.online_min_score is None:
                return format_html(
                    '<span id="newsletter-recipients-preview"><strong style="color:#b3261e">0 получателей.</strong> Укажите порог хотя бы для одного этапа.</span>'
                )
            breakdown = obj.get_threshold_breakdown()
            count = len(breakdown["total_ids"])
            if count == 0:
                return format_html(
                    '<span id="newsletter-recipients-preview"><strong style="color:#b3261e">0 получателей.</strong> Подходящих участников по заданным порогам не найдено.</span>'
                )
            word = plural_ru(count, "получатель", "получателя", "получателей")
            return format_html(
                '<span id="newsletter-recipients-preview"><strong>{}</strong> {} '
                '<span style="color:#5b6480">(очный: {}, дистанционный: {}, оба — учтены один раз: {})</span></span>',
                count, word,
                len(breakdown["offline_ids"]),
                len(breakdown["online_ids"]),
                len(breakdown["both_ids"]),
            )
        count = obj.recipients_count
        if count == 0:
            if obj.audience in (Newsletter.Audience.VENUE_PARTICIPANTS, Newsletter.Audience.VENUE_ORGANIZERS) and not obj.venue:
                hint = "Проверьте аудиторию и выбранную площадку."
            elif obj.audience in (
                Newsletter.Audience.SEASON_PARTICIPANTS,
                Newsletter.Audience.SEASON_SUBMITTED,
                Newsletter.Audience.SEASON_NOT_SUBMITTED,
                Newsletter.Audience.VENUE_BOOKED,
                Newsletter.Audience.VENUE_NOT_BOOKED,
            ) and not obj.season:
                hint = "Проверьте аудиторию и выбранный сезон."
            elif obj.audience in (
                Newsletter.Audience.ALL_PARTICIPANTS,
                Newsletter.Audience.INCOMPLETE_PROFILE,
                Newsletter.Audience.NO_CONSENT,
                Newsletter.Audience.ORGANIZERS,
                Newsletter.Audience.ADMINS,
            ):
                hint = "Подходящих пользователей не найдено."
            else:
                hint = "Проверьте аудиторию, сезон или площадку."
            return format_html(
                '<span id="newsletter-recipients-preview"><strong style="color:#b3261e">0 получателей.</strong> {}</span>',
                hint,
            )
        word = plural_ru(count, "получатель", "получателя", "получателей")
        return format_html('<span id="newsletter-recipients-preview"><strong>{}</strong> {}</span>', count, word)

    @admin.display(description="прогресс")
    def progress(self, obj):
        if not obj.pk or obj.status == Newsletter.Status.DRAFT:
            return "—"
        total = obj.deliveries.count()
        if not total:
            return "—"
        failed = obj.failed_count
        text = f"{obj.sent_count} из {total}"
        if failed:
            return format_html('{} <span style="color:#b3261e">(ошибок: {})</span>', text, failed)
        return text

    def save_model(self, request, obj, form, change):
        if not obj.created_by:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    # --- кнопка «Отправить рассылку» --------------------------------------

    def get_urls(self):
        custom = [
            path(
                "preview-recipients/",
                self.admin_site.admin_view(self.preview_recipients_view),
                name="mailing_newsletter_preview_recipients",
            ),
            path(
                "<int:pk>/send/",
                self.admin_site.admin_view(self.send_view),
                name="mailing_newsletter_send",
            ),
        ]
        return custom + super().get_urls()

    @staticmethod
    def _parse_threshold(raw):
        text = (raw or "").strip().replace(",", ".")
        if not text:
            return None, None
        try:
            val = Decimal(text)
        except InvalidOperation:
            return None, "Некорректное значение порога."
        if val < 0:
            return None, "Порог не может быть отрицательным."
        return val, None

    def preview_recipients_view(self, request):
        """AJAX-предпросмотр числа получателей при интерактивном подборе порогов."""
        if not self.has_view_permission(request):
            return JsonResponse({"error": "Недостаточно прав."}, status=403)

        audience = (request.GET.get("audience") or "").strip()
        if audience not in dict(Newsletter.Audience.choices):
            return JsonResponse({"error": "Некорректная аудитория."}, status=400)

        season = None
        raw_season = (request.GET.get("season") or "").strip()
        if raw_season.isdigit():
            season = Season.objects.filter(pk=int(raw_season)).first()

        venue = None
        raw_venue = (request.GET.get("venue") or "").strip()
        if raw_venue.isdigit():
            from apps.venues.models import Venue
            venue = Venue.objects.filter(pk=int(raw_venue)).first()

        offline_min, err_off = self._parse_threshold(request.GET.get("offline_min_score"))
        if err_off:
            return JsonResponse({"error": f"Очный этап: {err_off}"}, status=400)
        online_min, err_on = self._parse_threshold(request.GET.get("online_min_score"))
        if err_on:
            return JsonResponse({"error": f"Дистанционный этап: {err_on}"}, status=400)

        draft = Newsletter(
            audience=audience,
            season=season,
            venue=venue,
            offline_min_score=offline_min,
            online_min_score=online_min,
        )

        if audience == Newsletter.Audience.QUALIFYING_THRESHOLD:
            if not season:
                return JsonResponse({"count": 0, "word": "получателей", "hint": "Выберите сезон."})
            if offline_min is None and online_min is None:
                return JsonResponse({
                    "count": 0,
                    "word": "получателей",
                    "hint": "Укажите порог хотя бы для одного этапа.",
                })
            breakdown = draft.get_threshold_breakdown()
            count = len(breakdown["total_ids"])
            resp = JsonResponse({
                "count": count,
                "word": plural_ru(count, "получатель", "получателя", "получателей"),
                "offline_count": len(breakdown["offline_ids"]),
                "online_count": len(breakdown["online_ids"]),
                "both_count": len(breakdown["both_ids"]),
                "offline_min": format_points(offline_min) if offline_min is not None else None,
                "online_min": format_points(online_min) if online_min is not None else None,
                "hint": "Подходящих участников по заданным порогам не найдено." if count == 0 else "",
            })
            resp["Cache-Control"] = "private, no-store"
            return resp

        count = draft.recipients_count
        resp = JsonResponse({
            "count": count,
            "word": plural_ru(count, "получатель", "получателя", "получателей"),
            "hint": "Подходящих получателей не найдено." if count == 0 else "",
        })
        resp["Cache-Control"] = "private, no-store"
        return resp

    def send_view(self, request, pk):
        newsletter = get_object_or_404(Newsletter, pk=pk)

        if not self.has_change_permission(request, newsletter):
            messages.error(request, "Недостаточно прав для отправки рассылки.")
            return redirect("admin:mailing_newsletter_changelist")

        if request.method == "POST":
            if newsletter.status in (Newsletter.Status.QUEUED, Newsletter.Status.SENDING):
                messages.warning(request, "Эта рассылка уже отправляется.")
            else:
                count = queue_newsletter(newsletter)
                if count:
                    word = plural_ru(count, "получатель", "получателя", "получателей")
                    messages.success(
                        request,
                        f"Рассылка поставлена в очередь: {count} {word}. "
                        f"Письма уходят порциями, статус обновляется на этой странице.",
                    )
                else:
                    messages.error(request, "Получателей не нашлось — рассылка не поставлена.")
            return redirect("admin:mailing_newsletter_change", pk)

        recipients = newsletter.get_recipients()
        sample_user = recipients.first()
        threshold_info = None
        if newsletter.audience == Newsletter.Audience.QUALIFYING_THRESHOLD:
            breakdown = newsletter.get_threshold_breakdown()
            threshold_info = {
                "offline_min": format_points(newsletter.offline_min_score) if newsletter.offline_min_score is not None else None,
                "online_min": format_points(newsletter.online_min_score) if newsletter.online_min_score is not None else None,
                "offline_count": len(breakdown["offline_ids"]),
                "online_count": len(breakdown["online_ids"]),
                "both_count": len(breakdown["both_ids"]),
            }
        return render(request, "admin/mailing/newsletter/send_confirm.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "newsletter": newsletter,
            "count": recipients.count(),
            "sample": recipients[:10],
            "threshold_info": threshold_info,
            "preview": render_body(newsletter, sample_user) if sample_user else "",
            "title": "Отправка рассылки",
        })

    def change_view(self, request, object_id, form_url="", extra_context=None):
        extra_context = extra_context or {}
        extra_context["send_url"] = reverse("admin:mailing_newsletter_send", args=[object_id])
        extra_context["preview_recipients_url"] = reverse("admin:mailing_newsletter_preview_recipients")
        return super().change_view(request, object_id, form_url, extra_context)

    def add_view(self, request, form_url="", extra_context=None):
        extra_context = extra_context or {}
        extra_context["preview_recipients_url"] = reverse("admin:mailing_newsletter_preview_recipients")
        return super().add_view(request, form_url, extra_context)


@admin.register(Delivery)
class DeliveryAdmin(admin.ModelAdmin):
    list_display = ("email", "newsletter", "status", "sent_at")
    list_filter = ("status", "newsletter")
    search_fields = ("email",)
    readonly_fields = ("newsletter", "user", "email", "status", "error", "sent_at")

    def has_add_permission(self, request):
        return False
