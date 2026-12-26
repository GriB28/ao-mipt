"""Запись на площадку: перезапись не плодит дубли, закрытая запись не пускает."""

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.accounts.testing import make_eligible
from apps.participation.models import Registration, VenueBooking, VenueBookingError
from apps.seasons.models import Season, Stage
from apps.venues.models import Venue


class VenueBookingTest(TestCase):
    def setUp(self):
        now = timezone.now()
        self.season = Season.objects.create(year=2099, slug="s", title="S", is_active=True, is_published=True)
        self.stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.OFFLINE, slug="final", title="Финал",
            starts_at=now + timedelta(days=10), ends_at=now + timedelta(days=10, hours=4),
            registration_opens_at=now - timedelta(days=1),
            registration_closes_at=now + timedelta(days=5),
            is_published=True,
        )
        self.venue = Venue.objects.create(
            title="Школа", region="R", city="C", address="A",
            latitude=55.0, longitude=37.0, status=Venue.Status.APPROVED,
        )

    def _registration(self, n):
        user = User.objects.create_user(f"u{n}@b.ru", "pass12345")
        return Registration.objects.create(user=user, season=self.season)

    def test_booking_counts_participants(self):
        for i in range(3):
            VenueBooking.book(self._registration(i), self.stage, self.venue)
        self.assertEqual(self.venue.booked_count(self.stage), 3)

    def test_no_upper_limit_on_bookings(self):
        """Мест не ограничиваем: если придёт много, договариваемся вручную."""
        for i in range(50):
            VenueBooking.book(self._registration(i), self.stage, self.venue)
        self.assertEqual(self.venue.booked_count(self.stage), 50)

    def test_cancelled_booking_is_not_counted(self):
        booking = VenueBooking.book(self._registration(0), self.stage, self.venue)
        VenueBooking.book(self._registration(1), self.stage, self.venue)
        booking.status = VenueBooking.Status.CANCELLED
        booking.save()
        self.assertEqual(self.venue.booked_count(self.stage), 1)

    def test_rebooking_moves_participant_instead_of_duplicating(self):
        reg = self._registration(0)
        other = Venue.objects.create(
            title="Школа 2", region="R", city="C", address="B",
            latitude=56.0, longitude=38.0, status=Venue.Status.APPROVED,
        )
        VenueBooking.book(reg, self.stage, self.venue)
        VenueBooking.book(reg, self.stage, other)
        self.assertEqual(VenueBooking.objects.filter(registration=reg, stage=self.stage).count(), 1)
        self.assertEqual(self.venue.booked_count(self.stage), 0)
        self.assertEqual(other.booked_count(self.stage), 1)

    def test_booking_fails_when_registration_closed(self):
        self.stage.registration_closes_at = timezone.now() - timedelta(days=1)
        self.stage.save()
        with self.assertRaises(VenueBookingError):
            VenueBooking.book(self._registration(0), self.stage, self.venue)

    def test_booking_fails_for_unapproved_venue(self):
        self.venue.status = Venue.Status.PENDING
        self.venue.save()
        with self.assertRaises(VenueBookingError):
            VenueBooking.book(self._registration(0), self.stage, self.venue)


class VenueBookingViewTest(TestCase):
    """Кнопка «Записаться» на странице площадки — то, чего раньше не было."""

    def setUp(self):
        now = timezone.now()
        self.season = Season.objects.create(year=2098, slug="s98", title="S", is_active=True, is_published=True)
        self.stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.OFFLINE, slug="ochny", title="Очный тур",
            starts_at=now + timedelta(days=10), ends_at=now + timedelta(days=12),
            registration_opens_at=now - timedelta(days=1),
            registration_closes_at=now + timedelta(days=5),
            is_published=True,
        )
        self.venue = Venue.objects.create(
            title="Школа", region="R", city="C", address="A",
            latitude=55.0, longitude=37.0, status=Venue.Status.APPROVED,
        )
        self.venue.seasons.add(self.season)
        self.user = make_eligible(User.objects.create_user("kid@b.ru", "olymp12345"))

    def _book(self):
        return self.client.post(reverse("venues:book", args=[self.venue.pk]))

    def test_anonymous_is_sent_to_login(self):
        response = self._book()
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])
        self.assertEqual(VenueBooking.objects.count(), 0)

    def test_participant_can_book(self):
        self.client.force_login(self.user)
        self._book()
        self.assertEqual(self.venue.booked_count(self.stage), 1)

    def test_booking_creates_season_registration_if_missing(self):
        """Человек мог зарегистрироваться раньше, чем сезон стал активным."""
        self.client.force_login(self.user)
        self._book()
        self.assertTrue(Registration.objects.filter(user=self.user, season=self.season).exists())

    def test_second_booking_moves_instead_of_adding(self):
        other = Venue.objects.create(
            title="Школа 2", region="R", city="C", address="B",
            latitude=56.0, longitude=38.0, status=Venue.Status.APPROVED,
        )
        other.seasons.add(self.season)
        self.client.force_login(self.user)
        self._book()
        self.client.post(reverse("venues:book", args=[other.pk]))
        self.assertEqual(self.venue.booked_count(self.stage), 0)
        self.assertEqual(other.booked_count(self.stage), 1)

    def test_cancel_frees_the_place(self):
        self.client.force_login(self.user)
        self._book()
        self.client.post(reverse("venues:cancel_booking", args=[self.venue.pk]))
        self.assertEqual(self.venue.booked_count(self.stage), 0)

    def test_closed_registration_shows_error_and_books_nothing(self):
        self.stage.registration_closes_at = timezone.now() - timedelta(hours=1)
        self.stage.save()
        self.client.force_login(self.user)
        self._book()
        self.assertEqual(VenueBooking.objects.count(), 0)

    def test_get_does_not_book(self):
        """Запись меняет данные, поэтому только POST — иначе её сделает любой краулер."""
        self.client.force_login(self.user)
        response = self.client.get(reverse("venues:book", args=[self.venue.pk]))
        self.assertEqual(response.status_code, 405)
        self.assertEqual(VenueBooking.objects.count(), 0)

    def test_button_visible_on_venue_page(self):
        self.client.force_login(self.user)
        html = self.client.get(reverse("venues:detail", args=[self.venue.pk])).content.decode()
        self.assertIn("Записаться", html)
        self.assertNotIn("в разработке", html)


class VenueLedgerTest(TestCase):
    """Ведомость площадки: список участников, баллы, итоги, публикация."""

    def setUp(self):
        from apps.contest.models import Problem, Score
        from apps.seasons.models import Season, Stage

        now = timezone.now()
        self.season = Season.objects.create(year=2097, slug="s97", title="S",
                                            is_active=True, is_published=True)
        self.stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.OFFLINE, slug="ochny", title="Очный тур",
            starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=1),
            registration_opens_at=now - timedelta(days=2), is_published=True,
        )
        self.problems = [
            Problem.objects.create(stage=self.stage, number=n, title=f"Задача {n}",
                                   status=Problem.Status.APPROVED)
            for n in (1, 2)
        ]
        self.organizer = User.objects.create_user("led@e.ru", "olymp12345",
                                                  role=User.Role.ORGANIZER)
        self.stranger = User.objects.create_user("str@e.ru", "olymp12345",
                                                 role=User.Role.ORGANIZER)
        self.venue = Venue.objects.create(
            title="Школа", region="R", city="C", address="A",
            latitude=55.0, longitude=37.0, status=Venue.Status.APPROVED,
        )
        self.venue.managers.add(self.organizer)
        self.venue.seasons.add(self.season)

        self.kid = User.objects.create_user("kid7@e.ru", "olymp12345")
        self.registration = Registration.objects.create(user=self.kid, season=self.season)
        VenueBooking.book(self.registration, self.stage, self.venue)

        self.Score = Score

    def _url(self, name):
        return reverse(f"venues:{name}", args=[self.venue.pk])

    def test_manager_sees_who_signed_up(self):
        self.client.force_login(self.organizer)
        html = self.client.get(self._url("participants")).content.decode()
        self.assertIn(self.kid.email, html)

    def test_other_organizer_is_refused(self):
        """Чужая площадка — чужие персональные данные."""
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(self._url("participants")).status_code, 403)

    def test_participant_is_refused(self):
        self.client.force_login(self.kid)
        self.assertEqual(self.client.get(self._url("participants")).status_code, 403)

    def test_scores_are_saved_per_problem(self):
        self.client.force_login(self.organizer)
        self.client.post(self._url("participants"), {
            f"score-{self.registration.pk}-{self.problems[0].pk}": "7",
            f"score-{self.registration.pk}-{self.problems[1].pk}": "3.5",
        })
        points = {s.problem_id: s.points for s in self.Score.objects.all()}
        self.assertEqual(points[self.problems[0].pk], Decimal("7"))
        self.assertEqual(points[self.problems[1].pk], Decimal("3.5"))

    def test_comma_is_accepted_as_a_decimal_point(self):
        self.client.force_login(self.organizer)
        self.client.post(self._url("participants"), {
            f"score-{self.registration.pk}-{self.problems[0].pk}": "3,5",
        })
        self.assertEqual(self.Score.objects.get().points, Decimal("3.5"))

    def test_empty_cell_erases_the_score(self):
        self.client.force_login(self.organizer)
        self.client.post(self._url("participants"), {
            f"score-{self.registration.pk}-{self.problems[0].pk}": "7"})
        self.client.post(self._url("participants"), {
            f"score-{self.registration.pk}-{self.problems[0].pk}": ""})
        self.assertFalse(self.Score.objects.exists())

    def test_results_table_sums_and_ranks(self):
        self.client.force_login(self.organizer)
        self.client.post(self._url("participants"), {
            f"score-{self.registration.pk}-{self.problems[0].pk}": "7",
            f"score-{self.registration.pk}-{self.problems[1].pk}": "3",
        })
        response = self.client.get(self._url("results"))
        self.assertEqual(response.context["rows"][0]["total"], Decimal("10"))

    def test_scores_stay_hidden_until_an_admin_publishes_them(self):
        self.client.force_login(self.organizer)
        self.client.post(self._url("participants"), {
            f"score-{self.registration.pk}-{self.problems[0].pk}": "7"})

        self.client.force_login(self.kid)
        html = self.client.get(reverse("contest:my_submissions")).content.decode()
        self.assertNotIn("Результаты", html)

    def test_admin_button_opens_the_scores(self):
        admin = User.objects.create_user("adm@e.ru", "olymp12345", role=User.Role.ADMIN)
        self.venue.managers.add(admin)
        self.client.force_login(self.organizer)
        self.client.post(self._url("participants"), {
            f"score-{self.registration.pk}-{self.problems[0].pk}": "7"})

        self.client.force_login(admin)
        self.client.post(self._url("publish_results"))
        self.stage.refresh_from_db()
        self.assertTrue(self.stage.results_published)

        self.client.force_login(self.kid)
        html = self.client.get(reverse("contest:my_submissions")).content.decode()
        self.assertIn("Результаты", html)

    def test_organizer_cannot_publish_results(self):
        """Публикация — решение администратора, а не одной площадки."""
        self.client.force_login(self.organizer)
        response = self.client.post(self._url("publish_results"))
        self.assertEqual(response.status_code, 403)
        self.stage.refresh_from_db()
        self.assertFalse(self.stage.results_published)


class BookingRulesTest(TestCase):
    """Одна площадка на участника, и запись не закрывается после тура."""

    def setUp(self):
        from apps.seasons.models import Season, Stage

        now = timezone.now()
        self.season = Season.objects.create(year=2096, slug="s96", title="S",
                                            is_active=True, is_published=True)
        # Тур уже прошёл, дата закрытия записи не задана.
        self.stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.OFFLINE, slug="ochny", title="Очный тур",
            starts_at=now - timedelta(days=10), ends_at=now - timedelta(days=9),
            registration_opens_at=now - timedelta(days=20), is_published=True,
        )
        self.venues = [
            Venue.objects.create(title=f"Школа {i}", region="R", city="C", address=f"A{i}",
                                 latitude=55.0 + i, longitude=37.0, status=Venue.Status.APPROVED)
            for i in (1, 2)
        ]
        for venue in self.venues:
            venue.seasons.add(self.season)
        self.kid = make_eligible(User.objects.create_user("kid8@e.ru", "olymp12345"))

    def test_registration_stays_open_after_the_round(self):
        """На площадку приходят без регистрации — их заводят задним числом."""
        self.assertTrue(self.stage.registration_is_open)

    def test_closing_date_still_works_when_set(self):
        self.stage.registration_closes_at = timezone.now() - timedelta(days=1)
        self.stage.save()
        self.assertFalse(self.stage.registration_is_open)

    def test_participant_ends_up_on_exactly_one_venue(self):
        self.client.force_login(self.kid)
        for venue in self.venues:
            self.client.post(reverse("venues:book", args=[venue.pk]))

        bookings = VenueBooking.objects.filter(registration__user=self.kid).exclude(
            status=VenueBooking.Status.CANCELLED
        )
        self.assertEqual(bookings.count(), 1)
        # Первая запись создаётся, а перезапись на другую площадку после окончания тура запрещена
        self.assertEqual(bookings.first().venue, self.venues[0])

    def test_organizer_does_not_book_places(self):
        organizer = User.objects.create_user("o8@e.ru", "olymp12345", role=User.Role.ORGANIZER)
        self.client.force_login(organizer)
        response = self.client.post(reverse("venues:book", args=[self.venues[0].pk]))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(VenueBooking.objects.count(), 0)


class VenueManagementTest(TestCase):
    """Правка своей площадки, контакты и письмо участникам."""

    def setUp(self):
        from apps.seasons.models import Season, Stage

        now = timezone.now()
        self.season = Season.objects.create(year=2095, slug="s95", title="S",
                                            is_active=True, is_published=True)
        self.stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.OFFLINE, slug="ochny", title="Очный тур",
            starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=1),
            registration_opens_at=now - timedelta(days=2), is_published=True,
        )
        self.organizer = User.objects.create_user("man@e.ru", "olymp12345",
                                                  role=User.Role.ORGANIZER)
        self.venue = Venue.objects.create(
            title="Школа", region="Москва", city="Москва", address="A",
            latitude=55.7, longitude=37.6, status=Venue.Status.APPROVED,
            contact_name="Иванов", contact_phone="+7 900 000-00-00",
        )
        self.venue.managers.add(self.organizer)
        self.venue.seasons.add(self.season)

        self.kid = User.objects.create_user("kid5@e.ru", "olymp12345")
        registration = Registration.objects.create(user=self.kid, season=self.season)
        VenueBooking.book(registration, self.stage, self.venue)

    def _form_data(self, **extra):
        return {
            "title": "Школа", "region": "Москва", "city": "Москва", "address": "A",
            "latitude": "55.7", "longitude": "37.6",
            "description": "Вход со двора, сбор в 9:30.",
            "contact_name": "Иванов", "contact_phone": "+7 900 000-00-00",
            "contact_telegram": "", "contact_email": "",
        } | extra

    def test_manager_can_fix_the_description(self):
        self.client.force_login(self.organizer)
        self.client.post(reverse("venues:edit", args=[self.venue.pk]), self._form_data())
        self.venue.refresh_from_db()
        self.assertIn("Вход со двора", self.venue.description)

    def test_editing_does_not_send_the_venue_back_to_moderation(self):
        """Исправленная опечатка не должна убирать площадку с карты."""
        self.client.force_login(self.organizer)
        self.client.post(reverse("venues:edit", args=[self.venue.pk]), self._form_data())
        self.venue.refresh_from_db()
        self.assertEqual(self.venue.status, Venue.Status.APPROVED)

    def test_stranger_cannot_edit(self):
        other = User.objects.create_user("oth@e.ru", "olymp12345", role=User.Role.ORGANIZER)
        self.client.force_login(other)
        self.assertEqual(
            self.client.get(reverse("venues:edit", args=[self.venue.pk])).status_code, 403
        )

    def test_region_must_come_from_the_list(self):
        self.client.force_login(self.organizer)
        self.client.post(reverse("venues:edit", args=[self.venue.pk]),
                         self._form_data(region="Мордор"))
        self.venue.refresh_from_db()
        self.assertEqual(self.venue.region, "Москва")

    def test_phone_or_telegram_required(self):
        self.client.force_login(self.organizer)
        response = self.client.post(reverse("venues:edit", args=[self.venue.pk]),
                                    self._form_data(contact_phone="", contact_telegram=""))
        self.assertFormError(response.context["form"], "contact_phone",
                             "Укажите телефон или Telegram — хотя бы один способ связи.")

    def test_telegram_alone_is_enough(self):
        self.client.force_login(self.organizer)
        self.client.post(reverse("venues:edit", args=[self.venue.pk]),
                         self._form_data(contact_phone="", contact_telegram="@ivanov"))
        self.venue.refresh_from_db()
        self.assertEqual(self.venue.contact_telegram, "@ivanov")

    def test_point_on_the_map_is_required(self):
        self.client.force_login(self.organizer)
        response = self.client.post(reverse("venues:edit", args=[self.venue.pk]),
                                    self._form_data(latitude="", longitude=""))
        self.assertIn("Отметьте площадку на карте", response.content.decode())

    def test_mail_reaches_only_this_venue(self):
        from django.core import mail

        from apps.mailing.models import Newsletter

        # Участник другой площадки письма получать не должен.
        other_venue = Venue.objects.create(
            title="Школа 2", region="Москва", city="Москва", address="B",
            latitude=55.8, longitude=37.7, status=Venue.Status.APPROVED,
        )
        other_venue.seasons.add(self.season)
        stranger = User.objects.create_user("far@e.ru", "olymp12345")
        VenueBooking.book(
            Registration.objects.create(user=stranger, season=self.season),
            self.stage, other_venue,
        )

        self.client.force_login(self.organizer)
        self.client.post(reverse("venues:mail", args=[self.venue.pk]),
                         {"subject": "Сбор в 9:30", "body": "Здравствуйте, {{ first_name }}!"})

        self.assertEqual(Newsletter.objects.count(), 1)
        self.assertEqual([m.to for m in mail.outbox], [[self.kid.email]])

    def test_mail_substitutes_the_name(self):
        from django.core import mail

        from apps.accounts.models import ParticipantProfile

        ParticipantProfile.objects.create(user=self.kid, last_name="Тестов", first_name="Пётр",
                                          school="Ш", city="Москва", region="Москва")
        self.client.force_login(self.organizer)
        self.client.post(reverse("venues:mail", args=[self.venue.pk]),
                         {"subject": "Тема", "body": "Здравствуйте, {{ first_name }}!"})
        self.assertIn("Пётр", mail.outbox[0].body)

    def test_stranger_cannot_write_to_someone_elses_participants(self):
        other = User.objects.create_user("oth2@e.ru", "olymp12345", role=User.Role.ORGANIZER)
        self.client.force_login(other)
        self.assertEqual(
            self.client.get(reverse("venues:mail", args=[self.venue.pk])).status_code, 403
        )


class BookingNeedsProfileTest(TestCase):
    """На очную площадку — только с заполненной анкетой и загруженным согласием."""

    def setUp(self):
        from apps.accounts.models import ParticipantProfile

        now = timezone.now()
        season = Season.objects.create(year=2095, slug="s95", title="S", is_active=True, is_published=True)
        self.stage = Stage.objects.create(
            season=season, kind=Stage.Kind.OFFLINE, slug="ochny", title="Очный тур",
            starts_at=now + timedelta(days=10), ends_at=now + timedelta(days=12),
            registration_opens_at=now - timedelta(days=1), is_published=True,
        )
        self.venue = Venue.objects.create(title="Школа", region="R", city="C", address="A",
                                          latitude=55.0, longitude=37.0, status=Venue.Status.APPROVED)
        self.venue.seasons.add(season)
        # Почта подтверждена, но анкета пустая — обычный человек сразу после регистрации.
        self.kid = User.objects.create_user("new@e.ru", "olymp12345", email_confirmed=True)
        ParticipantProfile.objects.create(user=self.kid)
        self.client.force_login(self.kid)

    def test_venue_page_shows_what_is_missing_instead_of_the_button(self):
        html = self.client.get(reverse("venues:detail", args=[self.venue.pk])).content.decode()
        self.assertIn("заполнить анкету участника", html)
        self.assertNotIn(reverse("venues:book", args=[self.venue.pk]), html)

    def test_direct_request_does_not_book(self):
        """Даже в обход кнопки — запросом напрямую."""
        response = self.client.post(reverse("venues:book", args=[self.venue.pk]))
        self.assertRedirects(response, reverse("accounts:profile"))
        self.assertFalse(VenueBooking.objects.exists())

    def test_complete_profile_without_consent_is_not_enough(self):
        from apps.accounts.models import ConsentDocument
        from apps.accounts.testing import make_eligible

        make_eligible(self.kid)
        ConsentDocument.objects.filter(user=self.kid).delete()
        self.client.post(reverse("venues:book", args=[self.venue.pk]))
        self.assertFalse(VenueBooking.objects.exists())

    def test_profile_and_consent_open_booking(self):
        from apps.accounts.testing import make_eligible

        make_eligible(self.kid)
        self.client.post(reverse("venues:book", args=[self.venue.pk]))
        self.assertTrue(VenueBooking.objects.filter(venue=self.venue).exists())


class VenueBookingAdminTest(TestCase):
    def setUp(self):
        now = timezone.now()
        self.admin = User.objects.create_superuser("admin@test.ru", "adminpass")
        self.season = Season.objects.create(year=2030, slug="ao30", title="Сезон 2030", is_active=True, is_published=True)
        self.stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.OFFLINE, slug="ochny", title="Очный тур 2030",
            starts_at=now + timedelta(days=10), ends_at=now + timedelta(days=12),
            is_published=True,
        )
        self.venue = Venue.objects.create(
            title="Точка 1", region="Москва", city="Москва", address="Ленина 1",
            latitude=55.75, longitude=37.61, status=Venue.Status.APPROVED,
        )
        self.venue.seasons.add(self.season)

        from apps.accounts.models import ParticipantProfile
        self.student = User.objects.create_user("student_search@test.ru", "pass12345")
        ParticipantProfile.objects.create(
            user=self.student,
            last_name="Смирнов",
            first_name="Алексей",
            middle_name="Иванович",
            grade=9,
            school="Школа 1",
            city="Москва",
        )
        self.client.force_login(self.admin)

    def test_form_valid_and_save(self):
        from apps.participation.forms import VenueBookingAdminForm

        form = VenueBookingAdminForm(data={
            "user": self.student.pk,
            "season": self.season.pk,
            "stage": self.stage.pk,
            "venue": self.venue.pk,
            "status": VenueBooking.Status.BOOKED,
            "comment": "Записан вручную",
        })
        self.assertTrue(form.is_valid(), form.errors)
        booking = form.save()
        self.assertEqual(booking.registration.user, self.student)
        self.assertEqual(booking.registration.season, self.season)
        self.assertEqual(booking.venue, self.venue)
        self.assertEqual(booking.stage, self.stage)
        self.assertEqual(booking.status, VenueBooking.Status.BOOKED)
        self.assertEqual(booking.comment, "Записан вручную")

    def test_form_rebooking_updates_existing(self):
        from apps.participation.forms import VenueBookingAdminForm

        form1 = VenueBookingAdminForm(data={
            "user": self.student.pk,
            "season": self.season.pk,
            "stage": self.stage.pk,
            "venue": self.venue.pk,
            "status": VenueBooking.Status.BOOKED,
        })
        self.assertTrue(form1.is_valid())
        b1 = form1.save()

        venue2 = Venue.objects.create(
            title="Точка 2", region="Москва", city="Москва", address="Мира 2",
            latitude=55.76, longitude=37.62, status=Venue.Status.APPROVED,
        )
        venue2.seasons.add(self.season)

        form2 = VenueBookingAdminForm(data={
            "user": self.student.pk,
            "season": self.season.pk,
            "stage": self.stage.pk,
            "venue": venue2.pk,
            "status": VenueBooking.Status.ATTENDED,
        })
        self.assertTrue(form2.is_valid())
        b2 = form2.save()

        self.assertEqual(b1.pk, b2.pk)
        self.assertEqual(VenueBooking.objects.filter(registration__user=self.student).count(), 1)
        b2.refresh_from_db()
        self.assertEqual(b2.venue, venue2)
        self.assertEqual(b2.status, VenueBooking.Status.ATTENDED)

    def test_form_validation_venue_not_in_season(self):
        from apps.participation.forms import VenueBookingAdminForm

        venue_other = Venue.objects.create(
            title="Другая точка", region="R", city="C", address="A",
            latitude=55.0, longitude=37.0, status=Venue.Status.APPROVED,
        )
        form = VenueBookingAdminForm(data={
            "user": self.student.pk,
            "season": self.season.pk,
            "stage": self.stage.pk,
            "venue": venue_other.pk,
            "status": VenueBooking.Status.BOOKED,
        })
        self.assertFalse(form.is_valid())
        self.assertIn("venue", form.errors)

    def test_admin_add_view_get(self):
        url = reverse("admin:participation_venuebooking_add")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("venues_by_season_json", response.context)
        self.assertIn("search_participants_url", response.context)

    def test_admin_add_view_post_success(self):
        url = reverse("admin:participation_venuebooking_add")
        data = {
            "user": self.student.pk,
            "season": self.season.pk,
            "stage": self.stage.pk,
            "venue": self.venue.pk,
            "status": VenueBooking.Status.BOOKED,
            "comment": "Через админку",
        }
        response = self.client.post(url, data, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(VenueBooking.objects.filter(registration__user=self.student, venue=self.venue).exists())

    def test_admin_add_view_post_duplicate_participant_rejected_with_validation_error(self):
        # Первичная запись участника на площадку
        reg = Registration.objects.create(user=self.student, season=self.season)
        VenueBooking.objects.create(
            registration=reg,
            stage=self.stage,
            venue=self.venue,
            status=VenueBooking.Status.BOOKED,
        )

        # Попытка снова прикрепить этого же человека к той же площадке через админку
        url = reverse("admin:participation_venuebooking_add")
        data = {
            "user": self.student.pk,
            "season": self.season.pk,
            "stage": self.stage.pk,
            "venue": self.venue.pk,
            "status": VenueBooking.Status.BOOKED,
        }
        response = self.client.post(url, data)
        # Должен вернуться статус 200 (форма не сохраняется, а перерисовывается с ошибкой валидации, без 500 ошибки)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "уже прикреплён к точке")

    def test_search_participants_by_name(self):
        url = reverse("admin:participation_venuebooking_search_participants")
        response = self.client.get(url, {"q": "смирнов", "by": "name"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["id"], self.student.pk)
        self.assertIn("Смирнов Алексей", data["results"][0]["full_name"])

    def test_search_participants_by_email(self):
        url = reverse("admin:participation_venuebooking_search_participants")
        response = self.client.get(url, {"q": "student_search", "by": "email"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["id"], self.student.pk)

    def test_search_participants_by_all(self):
        url = reverse("admin:participation_venuebooking_search_participants")
        response = self.client.get(url, {"q": "Алексей", "by": "all"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data["results"]), 1)

    def test_search_participants_empty_query(self):
        url = reverse("admin:participation_venuebooking_search_participants")
        response = self.client.get(url, {"q": "", "by": "all"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertGreaterEqual(len(data["results"]), 1)

    def test_season_venues_endpoint(self):
        url = reverse("admin:participation_venuebooking_season_venues")
        response = self.client.get(url, {"season_id": self.season.pk})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["id"], self.season.pk)
        self.assertEqual(len(data["venues"]), 1)
        self.assertEqual(data["venues"][0]["id"], self.venue.pk)


class OfflineScanSecurityTest(TestCase):
    def test_upload_path_contains_random_segment(self):
        from apps.participation.models import offline_scan_upload_path

        now = timezone.now()
        season = Season.objects.create(year=2094, slug="ao94", title="S", is_active=True, is_published=True)
        stage = Stage.objects.create(
            season=season, kind=Stage.Kind.OFFLINE, slug="ochny", title="Очный",
            starts_at=now, ends_at=now + timedelta(days=1), is_published=True,
        )
        venue = Venue.objects.create(
            title="Школа", region="R", city="C", address="A",
            latitude=55.0, longitude=37.0, status=Venue.Status.APPROVED,
        )
        user = User.objects.create_user("scansec@b.ru", "pass12345")
        reg = Registration.objects.create(user=user, season=season)
        booking = VenueBooking.objects.create(registration=reg, stage=stage, venue=venue)

        p1 = offline_scan_upload_path(booking, "work.PDF")
        p2 = offline_scan_upload_path(booking, "work.PDF")
        self.assertTrue(p1.startswith(f"scans/ao94/ochny/user-{user.pk}/"))
        self.assertTrue(p1.endswith("/scan.pdf"))
        self.assertNotEqual(p1, p2)

    def test_nginx_blocks_private_media_prefixes(self):
        from pathlib import Path
        import re

        from django.conf import settings

        conf = (Path(settings.BASE_DIR) / "deploy" / "nginx" / "locations.conf").read_text(encoding="utf-8")
        for prefix in ("/media/solutions/", "/media/consents/", "/media/scans/"):
            with self.subTest(prefix=prefix):
                pattern = rf"location\s+{re.escape(prefix)}\s*\{{\s*return\s+404;\s*\}}"
                self.assertRegex(conf, pattern)


class OfflineScanCleanupTest(TestCase):
    def setUp(self):
        import tempfile

        from django.test import override_settings

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        override = override_settings(MEDIA_ROOT=self._tmp.name)
        override.enable()
        self.addCleanup(override.disable)

        now = timezone.now()
        self.season = Season.objects.create(year=2090, slug="ao90", title="AO90", is_active=True, is_published=True)
        self.stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.OFFLINE, slug="ochny", title="Очный",
            starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=1), is_published=True,
        )
        self.venue = Venue.objects.create(
            title="Школа", region="R", city="C", address="A",
            latitude=55.0, longitude=37.0, status=Venue.Status.APPROVED,
        )
        self.venue.seasons.add(self.season)
        self.organizer = User.objects.create_user("orgclean@b.ru", "pass12345", role=User.Role.ORGANIZER)
        self.kid = User.objects.create_user("kidclean@b.ru", "pass12345")
        self.reg = Registration.objects.create(user=self.kid, season=self.season)
        self.booking = VenueBooking.objects.create(registration=self.reg, stage=self.stage, venue=self.venue)

    def _pdf(self, name="work.pdf", body=b"%PDF-1.4 test"):
        from django.core.files.uploadedfile import SimpleUploadedFile

        return SimpleUploadedFile(name, body, content_type="application/pdf")

    def test_delete_scan_removes_empty_token_dir_but_keeps_user_dir(self):
        from pathlib import Path

        self.booking.work_scan = self._pdf()
        self.booking.save()
        file_path = Path(self.booking.work_scan.path)
        token_dir = file_path.parent
        user_dir = token_dir.parent
        self.assertTrue(file_path.exists())

        self.client.force_login(self.organizer)
        resp = self.client.post(reverse("venues:delete_work_scan", args=[self.booking.pk]))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(file_path.exists())
        self.assertFalse(token_dir.exists())
        self.assertTrue(user_dir.exists())

    def test_overwrite_scan_removes_old_empty_token_dir(self):
        from pathlib import Path

        self.booking.work_scan = self._pdf("old.pdf")
        self.booking.save()
        old_file = Path(self.booking.work_scan.path)
        old_token_dir = old_file.parent

        self.client.force_login(self.organizer)
        resp = self.client.post(
            reverse("venues:upload_work_scan"),
            {"booking_id": self.booking.pk, "work_scan": self._pdf("new.pdf", b"%PDF-1.4 new")},
        )
        self.assertEqual(resp.status_code, 302)
        self.booking.refresh_from_db()
        new_file = Path(self.booking.work_scan.path)
        self.assertFalse(old_file.exists())
        self.assertFalse(old_token_dir.exists())
        self.assertTrue(new_file.exists())
        self.assertNotEqual(new_file.parent, old_token_dir)

    def test_non_empty_token_dir_is_not_removed(self):
        from pathlib import Path

        from apps.participation.models import delete_offline_scan_file

        self.booking.work_scan = self._pdf()
        self.booking.save()
        file_path = Path(self.booking.work_scan.path)
        token_dir = file_path.parent
        extra_file = token_dir / "keep_me.txt"
        extra_file.write_text("do not delete", encoding="utf-8")

        delete_offline_scan_file(self.booking.work_scan)
        self.assertFalse(file_path.exists())
        self.assertTrue(token_dir.exists())
        self.assertTrue(extra_file.exists())

    def test_legacy_path_without_token_does_not_remove_user_dir(self):
        from pathlib import Path

        from apps.participation.models import _remove_empty_scan_token_dir

        legacy_dir = Path(self._tmp.name) / "scans" / "ao90" / "ochny" / f"user-{self.kid.pk}"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        _remove_empty_scan_token_dir(self.booking.work_scan.storage, f"scans/ao90/ochny/user-{self.kid.pk}/scan.pdf")
        self.assertTrue(legacy_dir.exists())

    def test_symlink_token_dir_is_not_removed(self):
        from pathlib import Path

        from apps.participation.models import _remove_empty_scan_token_dir

        target_dir = Path(self._tmp.name) / "outside_target"
        target_dir.mkdir(parents=True, exist_ok=True)
        user_dir = Path(self._tmp.name) / "scans" / "ao90" / "ochny" / f"user-{self.kid.pk}"
        user_dir.mkdir(parents=True, exist_ok=True)
        link_dir = user_dir / "toklink"
        link_dir.symlink_to(target_dir, target_is_directory=True)

        _remove_empty_scan_token_dir(
            self.booking.work_scan.storage,
            f"scans/ao90/ochny/user-{self.kid.pk}/toklink/scan.pdf",
        )
        self.assertTrue(link_dir.is_symlink())
        self.assertTrue(target_dir.exists())

    def test_path_outside_scans_root_is_never_removed(self):
        from pathlib import Path

        from apps.participation.models import _remove_empty_scan_token_dir

        other_dir = Path(self._tmp.name) / "other" / "ao90" / "ochny" / f"user-{self.kid.pk}" / "tok123"
        other_dir.mkdir(parents=True, exist_ok=True)
        _remove_empty_scan_token_dir(
            self.booking.work_scan.storage,
            f"other/ao90/ochny/user-{self.kid.pk}/tok123/scan.pdf",
        )
        self.assertTrue(other_dir.exists())

        _remove_empty_scan_token_dir(
            self.booking.work_scan.storage,
            "../other/ao90/ochny/user-1/tok123/scan.pdf",
        )
        self.assertTrue(other_dir.exists())

    def test_delete_booking_removes_scan_and_empty_token_dir(self):
        from pathlib import Path

        self.booking.work_scan = self._pdf()
        self.booking.save()
        file_path = Path(self.booking.work_scan.path)
        token_dir = file_path.parent
        user_dir = token_dir.parent

        self.client.force_login(self.organizer)
        resp = self.client.post(reverse("venues:delete_booking", args=[self.booking.pk]))
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(file_path.exists())
        self.assertFalse(token_dir.exists())
        self.assertTrue(user_dir.exists())

