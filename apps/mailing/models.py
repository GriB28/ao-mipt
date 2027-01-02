"""
Рассылки участникам.

Почему через очередь, а не «отправить прямо сейчас по кнопке»:
тысяча писем через SMTP — это несколько минут, за которые браузер
отвалится по таймауту, а половина писем уйдёт дважды при повторном нажатии.
Поэтому админ ставит рассылку в очередь, а отправляет её отдельная команда
(`manage.py send_newsletters`), запускаемая по cron раз в минуту.

Каждому получателю создаётся своя запись Delivery. Это даёт:
  * идемпотентность — повторный запуск не пошлёт письмо дважды;
  * возобновление — если процесс упал на 500-м письме, продолжим с 501-го;
  * ответ на вопрос «а Петрову письмо дошло?».
"""

from django.conf import settings
from django.db import models

from apps.core.models import TimeStampedModel
from apps.seasons.models import Season


class Newsletter(TimeStampedModel):
    class Audience(models.TextChoices):
        ALL_PARTICIPANTS = "all_participants", "Все зарегистрированные участники"
        INCOMPLETE_PROFILE = "incomplete_profile", "Зарегистрированные, но не заполнившие анкету"
        NO_CONSENT = "no_consent", "Зарегистрированные, но не отправившие скан согласия"
        SEASON_PARTICIPANTS = "season", "Участники выбранного сезона"
        SEASON_SUBMITTED = "submitted", "Сдавшие хотя бы одну задачу в сезоне"
        SEASON_NOT_SUBMITTED = "not_submitted", "Зарегистрированные, но ничего не сдавшие"
        VENUE_BOOKED = "venue_booked", "Записавшиеся на очный тур"
        VENUE_NOT_BOOKED = "venue_not_booked", "Завершившие регистрацию, но не выбравшие площадку"
        VENUE_PARTICIPANTS = "venue", "Записавшиеся на выбранную площадку"
        VENUE_ORGANIZERS = "venue_organizers", "Организаторы выбранной площадки"
        QUALIFYING_THRESHOLD = "qualifying_threshold", "Прошедшие по порогу баллов (очный и/или дистанционный этап)"
        ORGANIZERS = "organizers", "Все организаторы"
        ADMINS = "admins", "Администраторы"

    class Status(models.TextChoices):
        DRAFT = "draft", "Черновик"
        QUEUED = "queued", "В очереди на отправку"
        SENDING = "sending", "Отправляется"
        SENT = "sent", "Отправлена"
        FAILED = "failed", "Ошибка"

    subject = models.CharField("тема письма", max_length=250)
    body = models.TextField(
        "текст письма",
        help_text="Можно использовать {{ first_name }} и {{ last_name }} — подставится имя получателя.",
    )

    audience = models.CharField("кому", max_length=25, choices=Audience.choices,
                                default=Audience.ALL_PARTICIPANTS)
    season = models.ForeignKey(Season, on_delete=models.SET_NULL, null=True, blank=True,
                               verbose_name="сезон",
                               help_text="Нужен для аудиторий, привязанных к сезону.")
    venue = models.ForeignKey("venues.Venue", on_delete=models.CASCADE, null=True, blank=True,
                              related_name="newsletters", verbose_name="площадка",
                              help_text="Нужна для рассылки по одной площадке.")
    offline_min_score = models.DecimalField(
        "порог очного этапа",
        max_digits=7, decimal_places=2, null=True, blank=True,
        help_text="Минимальная сумма баллов на очном отборочном этапе (включительно). Пусто — не учитывать.",
    )
    online_min_score = models.DecimalField(
        "порог дистанционного этапа",
        max_digits=7, decimal_places=2, null=True, blank=True,
        help_text="Минимальная сумма баллов на дистанционном отборочном этапе (включительно). Пусто — не учитывать.",
    )

    status = models.CharField("статус", max_length=10, choices=Status.choices, default=Status.DRAFT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                   null=True, blank=True, verbose_name="автор")
    queued_at = models.DateTimeField("поставлена в очередь", null=True, blank=True)
    finished_at = models.DateTimeField("отправка завершена", null=True, blank=True)
    last_error = models.TextField("последняя ошибка", blank=True)

    class Meta:
        verbose_name = "рассылка"
        verbose_name_plural = "рассылки"
        ordering = ["-created_at"]

    def __str__(self):
        return self.subject

    def get_threshold_breakdown(self):
        """Разбивка прошедших по порогу для очного и дистанционного отбора (сезон обязателен).

        Возвращает словарь с множествами user_id:
          offline_ids, online_ids, both_ids, total_ids.
        Учитываются только активные участники с отборочного этапа (order=1, is_practice=False),
        без пропущенных задач (is_skipped=False) и без пустых (непроверенных) баллов.
        """
        from django.contrib.auth import get_user_model

        from apps.contest.models import Score
        from apps.contest.scoring import total as scoring_total
        from apps.seasons.models import Stage

        empty = {"offline_ids": set(), "online_ids": set(), "both_ids": set(), "total_ids": set()}
        if not self.season or (self.offline_min_score is None and self.online_min_score is None):
            return empty

        User = get_user_model()
        active_participants = set(
            User.objects.filter(is_active=True, role=User.Role.PARTICIPANT)
            .exclude(email="")
            .values_list("pk", flat=True)
        )
        if not active_participants:
            return empty

        def _passed_ids(kind, threshold):
            if threshold is None:
                return set()
            scores = (
                Score.objects.filter(
                    registration__season=self.season,
                    registration__user_id__in=active_participants,
                    problem__stage__season=self.season,
                    problem__stage__kind=kind,
                    problem__stage__is_practice=False,
                    problem__stage__order=1,
                    is_skipped=False,
                    points__isnull=False,
                )
                .select_related("registration", "problem")
            )
            by_user = {}
            for s in scores:
                by_user.setdefault(s.registration.user_id, []).append((s.problem, s.points))
            return {uid for uid, pairs in by_user.items() if scoring_total(pairs) >= threshold}

        offline_ids = _passed_ids(Stage.Kind.OFFLINE, self.offline_min_score)
        online_ids = _passed_ids(Stage.Kind.ONLINE, self.online_min_score)
        return {
            "offline_ids": offline_ids,
            "online_ids": online_ids,
            "both_ids": offline_ids & online_ids,
            "total_ids": offline_ids | online_ids,
        }

    def get_recipients(self):
        """Кому уйдёт письмо. Возвращает QuerySet пользователей."""
        from django.contrib.auth import get_user_model

        User = get_user_model()
        # Пишем только тем, кто активен и подтвердил почту —
        # иначе половина писем уйдёт в никуда и испортит репутацию домена.
        base = User.objects.filter(is_active=True).exclude(email="")

        a = self.Audience
        if self.audience == a.ALL_PARTICIPANTS:
            return base.filter(role=User.Role.PARTICIPANT)
        if self.audience == a.INCOMPLETE_PROFILE:
            from apps.accounts.models import ParticipantProfile

            complete_user_ids = ParticipantProfile.objects.filter(
                ParticipantProfile.complete_q()
            ).values("user_id")
            return base.filter(role=User.Role.PARTICIPANT).exclude(id__in=complete_user_ids)
        if self.audience == a.NO_CONSENT:
            from django.db.models import OuterRef, Subquery
            from apps.accounts.models import ConsentDocument, ParticipantProfile

            complete_user_ids = ParticipantProfile.objects.filter(
                ParticipantProfile.complete_q()
            ).values("user_id")

            latest_status = Subquery(
                ConsentDocument.objects.filter(user=OuterRef("pk"))
                .order_by("-created_at")
                .values("status")[:1]
            )
            return (
                base.filter(role=User.Role.PARTICIPANT)
                .filter(id__in=complete_user_ids)
                .annotate(latest_consent_status=latest_status)
                .filter(
                    models.Q(latest_consent_status__isnull=True)
                    | models.Q(latest_consent_status=ConsentDocument.Status.OUTDATED)
                )
            )
        if self.audience == a.ORGANIZERS:
            return base.filter(
                models.Q(role=User.Role.ORGANIZER) | models.Q(managed_venues__isnull=False)
            ).distinct()
        if self.audience == a.ADMINS:
            return base.filter(
                models.Q(role=User.Role.ADMIN) | models.Q(is_superuser=True)
            ).distinct()
        if self.audience == a.VENUE_PARTICIPANTS:
            # Единственная аудитория, которой сезон не нужен: площадка
            # уже задаёт и сезон, и круг людей.
            if not self.venue:
                return base.none()
            return (base.filter(registrations__bookings__venue=self.venue)
                        .exclude(registrations__bookings__status="cancelled")
                        .distinct())
        if self.audience == a.VENUE_ORGANIZERS:
            if not self.venue:
                return base.none()
            return base.filter(managed_venues=self.venue).distinct()

        if not self.season:
            return base.none()

        if self.audience == a.SEASON_PARTICIPANTS:
            return base.filter(registrations__season=self.season).distinct()
        if self.audience == a.SEASON_SUBMITTED:
            return base.filter(submissions__problem__stage__season=self.season).distinct()
        if self.audience == a.SEASON_NOT_SUBMITTED:
            return (base.filter(registrations__season=self.season)
                        .exclude(submissions__problem__stage__season=self.season)
                        .distinct())
        if self.audience == a.VENUE_BOOKED:
            return (base.filter(registrations__bookings__stage__season=self.season)
                        .exclude(registrations__bookings__status="cancelled")
                        .distinct())
        if self.audience == a.VENUE_NOT_BOOKED:
            from django.db.models import OuterRef, Subquery
            from apps.accounts.models import ConsentDocument, ParticipantProfile
            from apps.participation.models import VenueBooking

            complete_user_ids = ParticipantProfile.objects.filter(
                ParticipantProfile.complete_q()
            ).values("user_id")

            latest_status = Subquery(
                ConsentDocument.objects.filter(user=OuterRef("pk"))
                .order_by("-created_at")
                .values("status")[:1]
            )

            booked_user_ids = (
                VenueBooking.objects.filter(stage__season=self.season)
                .exclude(status=VenueBooking.Status.CANCELLED)
                .values("registration__user_id")
            )

            return (
                base.filter(role=User.Role.PARTICIPANT, email_confirmed=True)
                .filter(id__in=complete_user_ids)
                .annotate(latest_consent_status=latest_status)
                .filter(latest_consent_status__isnull=False)
                .exclude(latest_consent_status=ConsentDocument.Status.OUTDATED)
                .exclude(id__in=booked_user_ids)
            )
        if self.audience == a.QUALIFYING_THRESHOLD:
            breakdown = self.get_threshold_breakdown()
            if not breakdown["total_ids"]:
                return base.none()
            return base.filter(role=User.Role.PARTICIPANT, id__in=breakdown["total_ids"]).distinct()
        return base.none()

    @property
    def recipients_count(self):
        return self.get_recipients().count()

    @property
    def sent_count(self):
        return self.deliveries.filter(status=Delivery.Status.SENT).count()

    @property
    def failed_count(self):
        return self.deliveries.filter(status=Delivery.Status.FAILED).count()


class Delivery(TimeStampedModel):
    """Одно письмо одному человеку."""

    class Status(models.TextChoices):
        PENDING = "pending", "Ожидает"
        SENT = "sent", "Отправлено"
        FAILED = "failed", "Ошибка"

    newsletter = models.ForeignKey(Newsletter, on_delete=models.CASCADE,
                                   related_name="deliveries", verbose_name="рассылка")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             verbose_name="получатель")
    email = models.EmailField("адрес")
    status = models.CharField("статус", max_length=10, choices=Status.choices, default=Status.PENDING)
    error = models.TextField("ошибка", blank=True)
    sent_at = models.DateTimeField("отправлено", null=True, blank=True)

    class Meta:
        verbose_name = "письмо"
        verbose_name_plural = "письма"
        constraints = [
            models.UniqueConstraint(fields=["newsletter", "user"], name="one_delivery_per_user"),
        ]
        indexes = [models.Index(fields=["newsletter", "status"])]

    def __str__(self):
        return f"{self.email} — {self.get_status_display()}"
