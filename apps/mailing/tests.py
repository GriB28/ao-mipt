"""Рассылки: главное — не отправить письмо дважды и не промахнуться аудиторией."""

from datetime import timedelta
from decimal import Decimal

from django.core import mail
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import ParticipantProfile, User
from apps.contest.models import Problem, Submission
from apps.mailing.models import Delivery, Newsletter
from apps.mailing.services import queue_newsletter, render_body, send_pending
from apps.participation.models import Registration
from apps.seasons.models import Season, Stage


class NewsletterAudienceTest(TestCase):
    def setUp(self):
        self.season = Season.objects.create(year=2099, slug="s", title="S",
                                            is_active=True, is_published=True)
        self.stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.ONLINE, slug="online", title="Отбор",
            starts_at=timezone.now() - timedelta(days=1),
            ends_at=timezone.now() + timedelta(days=1), is_published=True,
        )
        self.problem = Problem.objects.create(stage=self.stage, number=1, title="З",
                                              max_score=Decimal(10), status=Problem.Status.APPROVED)

        self.submitted = self._participant("sub@e.ru")
        self.idle = self._participant("idle@e.ru")
        self.stranger = self._participant("stranger@e.ru", register=False)
        self.organizer = User.objects.create_user("org@e.ru", "pass12345",
                                                  role=User.Role.ORGANIZER)
        Submission.objects.create(user=self.submitted, problem=self.problem)

    def _participant(self, email, register=True):
        user = User.objects.create_user(email, "pass12345")
        ParticipantProfile.objects.create(user=user, last_name="Ф", first_name="И")
        if register:
            Registration.objects.create(user=user, season=self.season)
        return user

    def _emails(self, audience, season=None, venue=None):
        n = Newsletter.objects.create(subject="t", body="b", audience=audience, season=season, venue=venue)
        return set(n.get_recipients().values_list("email", flat=True))

    def test_all_participants_excludes_organizers(self):
        got = self._emails(Newsletter.Audience.ALL_PARTICIPANTS)
        self.assertIn("idle@e.ru", got)
        self.assertNotIn("org@e.ru", got)

    def test_incomplete_profile_audience(self):
        from apps.accounts.testing import make_eligible

        # self.idle and self.stranger have partial profiles (only first_name and last_name set)
        user_empty = User.objects.create_user("empty@e.ru", "pass12345")
        ParticipantProfile.objects.create(user=user_empty)

        user_no_profile = User.objects.create_user("no_profile@e.ru", "pass12345")

        user_complete = User.objects.create_user("complete@e.ru", "pass12345")
        make_eligible(user_complete)

        got = self._emails(Newsletter.Audience.INCOMPLETE_PROFILE)
        self.assertIn("empty@e.ru", got)
        self.assertIn("no_profile@e.ru", got)
        self.assertIn("idle@e.ru", got)
        self.assertIn("stranger@e.ru", got)
        self.assertNotIn("complete@e.ru", got)
        self.assertNotIn("org@e.ru", got)

        user_empty.is_active = False
        user_empty.save()
        got_after = self._emails(Newsletter.Audience.INCOMPLETE_PROFILE)
        self.assertNotIn("empty@e.ru", got_after)

    def test_no_consent_audience(self):
        from apps.accounts.models import ConsentDocument
        from apps.accounts.testing import make_eligible

        # 1. Complete profile, no consent
        u_no_consent = User.objects.create_user("noconsent@e.ru", "pass12345")
        make_eligible(u_no_consent)
        ConsentDocument.objects.filter(user=u_no_consent).delete()

        # 2. Complete profile, consent OUTDATED
        u_outdated = User.objects.create_user("outdated@e.ru", "pass12345")
        make_eligible(u_outdated)
        ConsentDocument.objects.filter(user=u_outdated).update(status=ConsentDocument.Status.OUTDATED)

        # 3. Complete profile, consent PENDING
        u_pending = User.objects.create_user("pending@e.ru", "pass12345")
        make_eligible(u_pending)
        ConsentDocument.objects.filter(user=u_pending).update(status=ConsentDocument.Status.PENDING)

        # 4. Complete profile, consent APPROVED
        u_approved = User.objects.create_user("approved@e.ru", "pass12345")
        make_eligible(u_approved)

        # 5. Incomplete profile (idle has only first_name and last_name, empty has empty profile)
        u_empty = User.objects.create_user("empty_profile@e.ru", "pass12345")
        ParticipantProfile.objects.create(user=u_empty)

        got = self._emails(Newsletter.Audience.NO_CONSENT)
        self.assertIn("noconsent@e.ru", got)
        self.assertIn("outdated@e.ru", got)
        self.assertNotIn("pending@e.ru", got)
        self.assertNotIn("approved@e.ru", got)
        self.assertNotIn("empty_profile@e.ru", got)
        self.assertNotIn("idle@e.ru", got)
        self.assertNotIn("org@e.ru", got)

        # Inactive user
        u_no_consent.is_active = False
        u_no_consent.save()
        self.assertNotIn("noconsent@e.ru", self._emails(Newsletter.Audience.NO_CONSENT))

    def test_season_participants_excludes_unregistered(self):
        got = self._emails(Newsletter.Audience.SEASON_PARTICIPANTS, self.season)
        self.assertNotIn("stranger@e.ru", got)
        self.assertIn("sub@e.ru", got)

    def test_not_submitted_audience(self):
        got = self._emails(Newsletter.Audience.SEASON_NOT_SUBMITTED, self.season)
        self.assertEqual(got, {"idle@e.ru"})

    def test_submitted_audience(self):
        got = self._emails(Newsletter.Audience.SEASON_SUBMITTED, self.season)
        self.assertEqual(got, {"sub@e.ru"})

    def test_inactive_users_never_receive_mail(self):
        self.idle.is_active = False
        self.idle.save()
        self.assertNotIn("idle@e.ru", self._emails(Newsletter.Audience.ALL_PARTICIPANTS))

    def test_season_audience_without_season_sends_to_nobody(self):
        self.assertEqual(self._emails(Newsletter.Audience.SEASON_PARTICIPANTS), set())

    def test_organizers_audience(self):
        from apps.venues.models import Venue
        venue = Venue.objects.create(title="Площадка", region="МСК", city="МСК", address="А", latitude=0, longitude=0)
        venue_mgr = User.objects.create_user("mgr@e.ru", "pass12345", role=User.Role.PARTICIPANT)
        venue.managers.add(venue_mgr)

        got = self._emails(Newsletter.Audience.ORGANIZERS)
        self.assertIn("org@e.ru", got)
        self.assertIn("mgr@e.ru", got)
        self.assertNotIn("idle@e.ru", got)

    def test_admins_audience(self):
        admin_user = User.objects.create_user("admin@e.ru", "pass12345", role=User.Role.ADMIN)
        superuser = User.objects.create_superuser("super@e.ru", "pass12345")

        got = self._emails(Newsletter.Audience.ADMINS)
        self.assertIn("admin@e.ru", got)
        self.assertIn("super@e.ru", got)
        self.assertNotIn("org@e.ru", got)
        self.assertNotIn("idle@e.ru", got)

    def test_venue_audiences(self):
        from apps.venues.models import Venue
        from apps.participation.models import VenueBooking

        v1 = Venue.objects.create(title="П1", region="МСК", city="МСК", address="А1", latitude=0, longitude=0)
        v2 = Venue.objects.create(title="П2", region="МСК", city="МСК", address="А2", latitude=0, longitude=0)

        org1 = User.objects.create_user("org1@e.ru", "pass12345", role=User.Role.ORGANIZER)
        org2 = User.objects.create_user("org2@e.ru", "pass12345", role=User.Role.ORGANIZER)
        v1.managers.add(org1)
        v2.managers.add(org2)

        p1 = self._participant("p1@e.ru")
        p2 = self._participant("p2@e.ru")
        p_cancelled = self._participant("pc@e.ru")

        reg1 = p1.registrations.get(season=self.season)
        reg2 = p2.registrations.get(season=self.season)
        reg_c = p_cancelled.registrations.get(season=self.season)

        VenueBooking.objects.create(registration=reg1, stage=self.stage, venue=v1, status=VenueBooking.Status.CONFIRMED)
        VenueBooking.objects.create(registration=reg2, stage=self.stage, venue=v2, status=VenueBooking.Status.CONFIRMED)
        VenueBooking.objects.create(registration=reg_c, stage=self.stage, venue=v1, status=VenueBooking.Status.CANCELLED)

        # Venue organizers
        got_v1_org = self._emails(Newsletter.Audience.VENUE_ORGANIZERS, venue=v1)
        self.assertEqual(got_v1_org, {"org1@e.ru"})
        self.assertEqual(self._emails(Newsletter.Audience.VENUE_ORGANIZERS, venue=None), set())

        # Venue participants
        got_v1_part = self._emails(Newsletter.Audience.VENUE_PARTICIPANTS, venue=v1)
        self.assertEqual(got_v1_part, {"p1@e.ru"})
        self.assertEqual(self._emails(Newsletter.Audience.VENUE_PARTICIPANTS, venue=None), set())

    def test_venue_not_booked_audience(self):
        from apps.accounts.models import ConsentDocument
        from apps.accounts.testing import make_eligible
        from apps.participation.models import VenueBooking
        from apps.venues.models import Venue

        v = Venue.objects.create(title="П_VNB", region="МСК", city="МСК", address="А", latitude=0, longitude=0)

        # 1. Eligible, no booking
        u_eligible = User.objects.create_user("eligible@e.ru", "pass12345")
        make_eligible(u_eligible)

        # 2. Eligible, has confirmed booking
        u_booked = User.objects.create_user("booked@e.ru", "pass12345")
        make_eligible(u_booked)
        reg_b = Registration.objects.create(user=u_booked, season=self.season)
        VenueBooking.objects.create(registration=reg_b, stage=self.stage, venue=v, status=VenueBooking.Status.CONFIRMED)

        # 3. Eligible, booking cancelled
        u_cancelled = User.objects.create_user("cancelled_b@e.ru", "pass12345")
        make_eligible(u_cancelled)
        reg_c = Registration.objects.create(user=u_cancelled, season=self.season)
        VenueBooking.objects.create(registration=reg_c, stage=self.stage, venue=v, status=VenueBooking.Status.CANCELLED)

        # 4. Incomplete profile (idle in setUp is not eligible)

        # 5. Complete profile, no consent
        u_no_consent = User.objects.create_user("noconsent2@e.ru", "pass12345")
        make_eligible(u_no_consent)
        ConsentDocument.objects.filter(user=u_no_consent).delete()

        # Without season -> nobody
        self.assertEqual(self._emails(Newsletter.Audience.VENUE_NOT_BOOKED, season=None), set())

        # With season
        got = self._emails(Newsletter.Audience.VENUE_NOT_BOOKED, season=self.season)
        self.assertIn("eligible@e.ru", got)
        self.assertIn("cancelled_b@e.ru", got)
        self.assertNotIn("booked@e.ru", got)
        self.assertNotIn("idle@e.ru", got)
        self.assertNotIn("noconsent2@e.ru", got)
        self.assertNotIn("org@e.ru", got)

        # Inactive user
        u_eligible.is_active = False
        u_eligible.save()
        self.assertNotIn("eligible@e.ru", self._emails(Newsletter.Audience.VENUE_NOT_BOOKED, season=self.season))


class NewsletterAdminFormTest(TestCase):
    def setUp(self):
        from apps.mailing.admin import NewsletterAdminForm
        from apps.venues.models import Venue
        self.form_class = NewsletterAdminForm
        self.season = Season.objects.create(year=2099, slug="s", title="S")
        self.venue = Venue.objects.create(title="П", region="МСК", city="МСК", address="А", latitude=0, longitude=0)

    def test_venue_required_for_venue_audiences(self):
        form = self.form_class(data={
            "subject": "Тест",
            "body": "Тест",
            "audience": Newsletter.Audience.VENUE_ORGANIZERS,
        })
        self.assertFalse(form.is_valid())
        self.assertIn("venue", form.errors)

        form_valid = self.form_class(data={
            "subject": "Тест",
            "body": "Тест",
            "audience": Newsletter.Audience.VENUE_ORGANIZERS,
            "venue": self.venue.pk,
            "season": self.season.pk,
        })
        self.assertTrue(form_valid.is_valid())
        # Season is cleared when venue audience is used
        self.assertIsNone(form_valid.cleaned_data["season"])

    def test_season_required_for_season_audiences(self):
        for aud in (Newsletter.Audience.SEASON_PARTICIPANTS, Newsletter.Audience.VENUE_NOT_BOOKED):
            with self.subTest(audience=aud):
                form = self.form_class(data={
                    "subject": "Тест",
                    "body": "Тест",
                    "audience": aud,
                })
                self.assertFalse(form.is_valid())
                self.assertIn("season", form.errors)

                form_valid = self.form_class(data={
                    "subject": "Тест",
                    "body": "Тест",
                    "audience": aud,
                    "season": self.season.pk,
                    "venue": self.venue.pk,
                })
                self.assertTrue(form_valid.is_valid())
                # Venue is cleared when season audience is used
                self.assertIsNone(form_valid.cleaned_data["venue"])

    def test_global_audiences_clear_season_and_venue(self):
        for aud in (Newsletter.Audience.ALL_PARTICIPANTS, Newsletter.Audience.INCOMPLETE_PROFILE, Newsletter.Audience.NO_CONSENT):
            with self.subTest(audience=aud):
                form = self.form_class(data={
                    "subject": "Тест",
                    "body": "Тест",
                    "audience": aud,
                    "season": self.season.pk,
                    "venue": self.venue.pk,
                })
                self.assertTrue(form.is_valid())
                self.assertIsNone(form.cleaned_data["season"])
                self.assertIsNone(form.cleaned_data["venue"])


class NewsletterSendingTest(TestCase):
    def setUp(self):
        for i in range(3):
            user = User.objects.create_user(f"u{i}@e.ru", "pass12345")
            ParticipantProfile.objects.create(user=user, last_name="Иванов", first_name="Иван")
        self.newsletter = Newsletter.objects.create(
            subject="Тема", body="Привет, {{ first_name }}!",
            audience=Newsletter.Audience.ALL_PARTICIPANTS,
        )

    def test_queue_creates_one_delivery_per_recipient(self):
        self.assertEqual(queue_newsletter(self.newsletter), 3)
        self.assertEqual(Delivery.objects.count(), 3)
        self.assertEqual(self.newsletter.status, Newsletter.Status.QUEUED)

    def test_queueing_twice_does_not_duplicate(self):
        queue_newsletter(self.newsletter)
        queue_newsletter(self.newsletter)
        self.assertEqual(Delivery.objects.count(), 3)

    def test_sending_delivers_and_marks_done(self):
        queue_newsletter(self.newsletter)
        stats = send_pending()
        self.assertEqual(stats["sent"], 3)
        self.assertEqual(len(mail.outbox), 3)
        self.newsletter.refresh_from_db()
        self.assertEqual(self.newsletter.status, Newsletter.Status.SENT)

    def test_second_send_does_not_resend(self):
        queue_newsletter(self.newsletter)
        send_pending()
        mail.outbox.clear()
        self.assertEqual(send_pending()["sent"], 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_batch_limit_is_respected(self):
        queue_newsletter(self.newsletter)
        self.assertEqual(send_pending(limit=2)["sent"], 2)
        self.newsletter.refresh_from_db()
        self.assertEqual(self.newsletter.status, Newsletter.Status.SENDING)

    def test_name_is_substituted(self):
        user = User.objects.get(email="u0@e.ru")
        self.assertEqual(render_body(self.newsletter, user), "Привет, Иван!")

    def test_each_letter_goes_to_one_address_only(self):
        """Адреса школьников не должны светиться друг другу."""
        queue_newsletter(self.newsletter)
        send_pending()
        for message in mail.outbox:
            self.assertEqual(len(message.to), 1)
            self.assertFalse(message.cc)
            self.assertFalse(message.bcc)


class QualifyingThresholdNewsletterTest(TestCase):
    """Рассылка по порогам очного и/или дистанционного отбора (без дублей)."""

    def setUp(self):
        from apps.contest.models import Score

        now = timezone.now()
        self.season = Season.objects.create(
            year=2031, slug="qual-2031", title="Сезон 2031", is_active=True, is_published=True,
        )
        self.offline_stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.OFFLINE, slug="ochny", title="Очный этап",
            order=1, starts_at=now - timedelta(days=30), ends_at=now - timedelta(days=20), is_published=True,
        )
        self.online_stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.ONLINE, slug="otbor-1", title="Дистанционный этап",
            order=1, starts_at=now - timedelta(days=20), ends_at=now - timedelta(days=1), is_published=True,
        )
        self.practice_stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.ONLINE, slug="trenirovka", title="Песочница",
            order=99, starts_at=now - timedelta(days=50), ends_at=now + timedelta(days=50),
            is_published=True, is_practice=True,
        )
        self.second_stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.ONLINE, slug="otbor-2", title="Второй тур",
            order=2, starts_at=now + timedelta(days=10), ends_at=now + timedelta(days=20), is_published=True,
        )
        self.final_stage = Stage.objects.create(
            season=self.season, kind=Stage.Kind.OFFLINE, slug="final", title="Финал",
            order=3, starts_at=now + timedelta(days=40), ends_at=now + timedelta(days=45), is_published=True,
        )

        self.p_off = Problem.objects.create(stage=self.offline_stage, number="1.1", title="О1", status=Problem.Status.APPROVED)
        self.p_off_skip = Problem.objects.create(stage=self.offline_stage, number="2.1", title="О2", status=Problem.Status.APPROVED)
        self.p_on = Problem.objects.create(stage=self.online_stage, number="1", title="Д1", status=Problem.Status.APPROVED)
        self.p_prac = Problem.objects.create(stage=self.practice_stage, number="1", title="П1", status=Problem.Status.APPROVED)
        self.p_sec = Problem.objects.create(stage=self.second_stage, number="1", title="В1", status=Problem.Status.APPROVED)
        self.p_fin = Problem.objects.create(stage=self.final_stage, number="1", title="Ф1", status=Problem.Status.APPROVED)

        self.admin = User.objects.create_superuser("adm_mail@e.ru", "pass12345")
        self.org = User.objects.create_user("org_mail@e.ru", "pass12345", role=User.Role.ORGANIZER)

        self.u_off = self._make_user("off@e.ru")
        self.u_on = self._make_user("on@e.ru")
        self.u_both = self._make_user("both@e.ru")
        self.u_low = self._make_user("low@e.ru")
        self.u_inactive = self._make_user("inactive@e.ru", is_active=False)

        # u_off: очный 40 (точно на пороге), дистанционный 10
        Score.objects.create(registration=self._reg(self.u_off), problem=self.p_off, points=Decimal("40"))
        Score.objects.create(registration=self._reg(self.u_off), problem=self.p_on, points=Decimal("10"))
        # u_on: очный 10 (+ пропущенная 99 — не должна считаться), дистанционный 55.5
        Score.objects.create(registration=self._reg(self.u_on), problem=self.p_off, points=Decimal("10"))
        Score.objects.create(registration=self._reg(self.u_on), problem=self.p_off_skip, points=Decimal("99"), is_skipped=True)
        Score.objects.create(registration=self._reg(self.u_on), problem=self.p_on, points=Decimal("55.5"))
        # u_both: проходит оба (очный 50, дистанционный 60)
        Score.objects.create(registration=self._reg(self.u_both), problem=self.p_off, points=Decimal("50"))
        Score.objects.create(registration=self._reg(self.u_both), problem=self.p_on, points=Decimal("60"))
        # u_low: не проходит отбор, но имеет огромные баллы в песочнице/втором туре/финале (не считаются!)
        Score.objects.create(registration=self._reg(self.u_low), problem=self.p_off, points=Decimal("5"))
        Score.objects.create(registration=self._reg(self.u_low), problem=self.p_on, points=Decimal("5"))
        Score.objects.create(registration=self._reg(self.u_low), problem=self.p_prac, points=Decimal("100"))
        Score.objects.create(registration=self._reg(self.u_low), problem=self.p_sec, points=Decimal("100"))
        Score.objects.create(registration=self._reg(self.u_low), problem=self.p_fin, points=Decimal("100"))
        # u_inactive: проходит, но деактивирован
        Score.objects.create(registration=self._reg(self.u_inactive), problem=self.p_off, points=Decimal("90"))
        # org: даже с баллами не попадает
        Score.objects.create(registration=self._reg(self.org), problem=self.p_off, points=Decimal("90"))

    def _make_user(self, email, is_active=True):
        u = User.objects.create_user(email, "pass12345", is_active=is_active)
        ParticipantProfile.objects.create(user=u, last_name="Т", first_name="И")
        return u

    def _reg(self, user):
        reg, _ = Registration.objects.get_or_create(user=user, season=self.season)
        return reg

    def test_union_without_duplicates_and_exact_boundary(self):
        n = Newsletter.objects.create(
            subject="Приглашение",
            body="Здравствуйте!",
            audience=Newsletter.Audience.QUALIFYING_THRESHOLD,
            season=self.season,
            offline_min_score=Decimal("40"),
            online_min_score=Decimal("55.5"),
        )
        breakdown = n.get_threshold_breakdown()
        self.assertEqual(breakdown["offline_ids"], {self.u_off.pk, self.u_both.pk})
        self.assertEqual(breakdown["online_ids"], {self.u_on.pk, self.u_both.pk})
        self.assertEqual(breakdown["both_ids"], {self.u_both.pk})
        self.assertEqual(
            set(n.get_recipients().values_list("email", flat=True)),
            {"off@e.ru", "on@e.ru", "both@e.ru"},
        )
        # При постановке в очередь u_both получает ровно одно письмо.
        self.assertEqual(queue_newsletter(n), 3)
        self.assertEqual(Delivery.objects.filter(newsletter=n, user=self.u_both).count(), 1)
        stats = send_pending()
        self.assertEqual(stats["sent"], 3)
        self.assertEqual(len(mail.outbox), 3)

    def test_single_threshold_only(self):
        n_off = Newsletter.objects.create(
            subject="Только очный", body="b",
            audience=Newsletter.Audience.QUALIFYING_THRESHOLD,
            season=self.season, offline_min_score=Decimal("40"), online_min_score=None,
        )
        self.assertEqual(set(n_off.get_recipients().values_list("email", flat=True)), {"off@e.ru", "both@e.ru"})

        n_on = Newsletter.objects.create(
            subject="Только онлайн", body="b",
            audience=Newsletter.Audience.QUALIFYING_THRESHOLD,
            season=self.season, offline_min_score=None, online_min_score=Decimal("55.5"),
        )
        self.assertEqual(set(n_on.get_recipients().values_list("email", flat=True)), {"on@e.ru", "both@e.ru"})

    def test_interactive_preview_endpoint_and_admin_pages(self):
        from django.urls import reverse

        preview_url = reverse("admin:mailing_newsletter_preview_recipients")

        # Организатор не имеет доступа к админскому endpoint.
        self.client.force_login(self.org)
        self.assertIn(self.client.get(preview_url).status_code, (302, 403))

        self.client.force_login(self.admin)
        # Интерактивный расчёт по обоим порогам (с запятой в дробном числе).
        resp = self.client.get(preview_url, {
            "audience": Newsletter.Audience.QUALIFYING_THRESHOLD,
            "season": self.season.pk,
            "offline_min_score": "40",
            "online_min_score": "55,5",
        })
        self.assertEqual(resp.status_code, 200)
        cache_control = resp.get("Cache-Control", "")
        self.assertIn("private", cache_control)
        self.assertIn("no-store", cache_control)
        data = resp.json()
        self.assertEqual(data["count"], 3)
        self.assertEqual(data["offline_count"], 2)
        self.assertEqual(data["online_count"], 2)
        self.assertEqual(data["both_count"], 1)

        # Отрицательный или некорректный порог -> 400.
        self.assertEqual(
            self.client.get(preview_url, {
                "audience": Newsletter.Audience.QUALIFYING_THRESHOLD,
                "season": self.season.pk,
                "offline_min_score": "-5",
            }).status_code,
            400,
        )

        # Страница создания и подтверждения отправки содержат пороги и разбивку.
        from django.utils.html import escapejs

        add_page = self.client.get(reverse("admin:mailing_newsletter_add"))
        self.assertEqual(add_page.status_code, 200)
        self.assertContains(add_page, escapejs(preview_url))
        self.assertContains(add_page, "id_offline_min_score")
        self.assertContains(add_page, "id_online_min_score")

        n = Newsletter.objects.create(
            subject="Второй тур", body="Привет!",
            audience=Newsletter.Audience.QUALIFYING_THRESHOLD,
            season=self.season,
            offline_min_score=Decimal("40"),
            online_min_score=Decimal("55.5"),
        )
        confirm = self.client.get(reverse("admin:mailing_newsletter_send", args=[n.pk]))
        self.assertEqual(confirm.status_code, 200)
        self.assertContains(confirm, "очный ≥ 40")
        self.assertContains(confirm, "дистанционный ≥ 55.5")
        self.assertContains(confirm, "оба (учтены один раз): 1")

    def test_form_validation_requires_season_and_threshold(self):
        from apps.mailing.admin import NewsletterAdminForm

        form_no_thresh = NewsletterAdminForm(data={
            "subject": "t", "body": "b",
            "audience": Newsletter.Audience.QUALIFYING_THRESHOLD,
            "season": self.season.pk,
        })
        self.assertFalse(form_no_thresh.is_valid())
        self.assertIn("offline_min_score", form_no_thresh.errors)

        form_no_season = NewsletterAdminForm(data={
            "subject": "t", "body": "b",
            "audience": Newsletter.Audience.QUALIFYING_THRESHOLD,
            "offline_min_score": "10",
        })
        self.assertFalse(form_no_season.is_valid())
        self.assertIn("season", form_no_season.errors)

