from datetime import timedelta, time
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from finance.models import Payment
from finance.views import _receipt_paid_for_month
from pgadmin.models import PG, PGAdmin, CustomWhatsAppMessage, CustomWhatsAppSend
from pgadmin.whatsapp_cloud import normalize_phone, WhatsAppCloudError
from pgadmin.custom_whatsapp import MessageForm
from .models import Booking, Room, RoomShareStatus, ResidentApplication, ResidentAbsence
from .attendance import staying_counts
from .application_forms import ResidentApplicationForm
from .validation import parent_contact_errors
from .utils import sync_room_share_statuses


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class ObjectiveTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.user = get_user_model().objects.create_user(username='resident', email='resident@example.com')
        self.admin = get_user_model().objects.create_user(username='manager')
        self.pg = PG.objects.create(name='Objective PG', address='Test')
        PGAdmin.objects.create(user=self.admin, pg=self.pg)
        self.room = Room.objects.create(pg=self.pg, room_no='1')
        self.share = RoomShareStatus.objects.create(room=self.room, share_no=1)
        self.booking = Booking.objects.create(user=self.user, pg=self.pg, room=self.room, share_no=1, is_advance=True, joining_date=self.today)
        self.app = ResidentApplication.objects.create(booking=self.booking, pg=self.pg, room=self.room, user=self.user, name='Resident Full Name', email=self.user.email, phone='9876543210', status='pending')
        for target in ('pgadmin.views.send_mail', 'pgadmin.views.send_push_to_user'):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    def complete_application(self):
        values = dict(dob='1990-01-01', age=36, whatsapp_number='9876543210', father_name='Father', father_phone='9876543211', mother_name='Mother', mother_phone='9876543212', address='Test', date_of_admission=self.today, food_pref='veg', marital_status='single', education='Graduate', occupation='employee', org_name='Company', org_address='Test', aadhaar_number='123456789012', selfie_url='https://example.com/selfie', aadhaar_file_url='https://example.com/id', decl_valuables=True, decl_notice=True, decl_deposit=True, decl_truth=True, status='submitted')
        for key, value in values.items():
            setattr(self.app, key, value)
        self.app.save()

    def test_parent_contacts_compare_country_codes(self):
        errors = parent_contact_errors({'phone': '9876543210', 'whatsapp_number': '+91 9876543211', 'father_phone': '+91 9876543210', 'mother_phone': '9876543211'})
        self.assertEqual(set(errors), {'father_phone', 'mother_phone'})
        duplicate_parent_errors = parent_contact_errors({
            'father_phone': '9876543212',
            'mother_phone': '+91 98765 43212',
        })
        self.assertIn('mother_phone', duplicate_parent_errors)
        self.assertIn('different', duplicate_parent_errors['mother_phone'])

        form = ResidentApplicationForm({'phone': '9876543210', 'whatsapp_number': '+919876543211', 'father_phone': '9876543211', 'mother_phone': '9876543210'})
        self.assertFalse(form.is_valid())
        self.assertIn("Please provide the father's phone number", ' '.join(form.errors['father_phone']))

        duplicate_parent_form = ResidentApplicationForm({
            'phone': '9876543210',
            'whatsapp_number': '9876543210',
            'father_phone': '9876543212',
            'mother_phone': '9876543212',
        })
        self.assertFalse(duplicate_parent_form.is_valid())
        self.assertIn('mother_phone', duplicate_parent_form.errors)

    def test_unconfirmed_due_reservation_requires_full_application(self):
        self.client.force_login(self.admin)
        self.client.post(reverse('pg_booking_approve', args=[self.booking.pk]))
        self.booking.refresh_from_db()
        self.assertEqual(self.booking.status, Booking.PENDING)
        self.assertIsNone(self.booking.final_confirmed_at)

    def test_first_confirmation_on_joining_date_is_final(self):
        self.complete_application()
        self.client.force_login(self.admin)
        self.client.post(reverse('pg_booking_approve', args=[self.booking.pk]))
        self.booking.refresh_from_db(); self.app.refresh_from_db(); self.share.refresh_from_db()
        self.assertIsNotNone(self.booking.final_confirmed_at)
        self.assertEqual(self.app.status, 'confirmed')
        self.assertEqual(self.share.status, RoomShareStatus.OCCUPIED)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('application_fill', args=[self.booking.pk])).status_code, 302)

    def test_future_reservation_remains_editable_and_queued(self):
        self.booking.joining_date = self.today + timedelta(days=1)
        self.booking.save()
        self.client.force_login(self.admin)
        self.client.post(reverse('pg_booking_approve', args=[self.booking.pk]), {'confirm_application': 'on'})
        self.booking.refresh_from_db(); self.app.refresh_from_db()
        self.assertEqual(self.booking.status, Booking.APPROVED)
        self.assertIsNotNone(self.booking.reservation_confirmed_at)
        self.assertIsNone(self.booking.final_confirmed_at)
        self.assertNotEqual(self.app.status, 'confirmed')
        page = self.client.get(reverse('pg_bookings_pending'), {'type': 'advance'})
        self.assertContains(page, 'Resident Full Name')
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('application_fill', args=[self.booking.pk])).status_code, 200)
        self.booking.joining_date = self.today
        self.booking.save()
        sync_room_share_statuses(self.pg)
        self.share.refresh_from_db()
        self.assertEqual(self.share.status, RoomShareStatus.RESERVED)

    def test_approved_reservation_can_receive_final_confirmation(self):
        self.complete_application()
        self.booking.status = Booking.APPROVED
        self.booking.save()
        self.client.force_login(self.admin)
        response = self.client.get(reverse('pg_bookings_pending'), {'type': 'advance'})
        self.assertContains(response, 'Final Confirmation')
        self.client.post(reverse('pg_booking_approve', args=[self.booking.pk]))
        self.booking.refresh_from_db()
        self.assertIsNotNone(self.booking.final_confirmed_at)
        response = self.client.get(reverse('pg_bookings_pending'), {'type': 'advance'})
        self.assertNotContains(response, 'Resident Full Name')

    def test_final_confirmation_rejects_other_pg_admin(self):
        self.complete_application()
        other = get_user_model().objects.create_user(username='outsider')
        pg = PG.objects.create(name='Other PG', address='Test')
        PGAdmin.objects.create(user=other, pg=pg)
        self.client.force_login(other)
        self.client.post(reverse('pg_booking_approve', args=[self.booking.pk]))
        self.booking.refresh_from_db()
        self.assertIsNone(self.booking.final_confirmed_at)

    def activate(self):
        self.booking.is_advance = False
        self.booking.status = Booking.APPROVED
        self.booking.save()

    def test_attendance_boundary_periods_and_overlap_deduplication(self):
        self.activate()
        ResidentAbsence.objects.create(booking=self.booking, from_date=self.today, from_period=1, to_date=self.today + timedelta(days=1), to_period=0)
        ResidentAbsence.objects.create(booking=self.booking, from_date=self.today, from_period=2, to_date=self.today + timedelta(days=1), to_period=0)
        days = [self.today, self.today + timedelta(days=1)]
        self.assertEqual([r['counts'] for r in staying_counts(self.pg, days)], [[1, 0, 0], [0, 1, 1]])

    def test_attendance_daywise_meal_cutoffs_and_advance_exclusion(self):
        self.assertEqual(staying_counts(self.pg, [self.today])[0]['counts'], [0, 0, 0])
        self.booking.is_advance = False
        self.booking.status = Booking.APPROVED
        self.booking.booking_type = Booking.DAYWISE
        self.booking.start_time = time(10)
        self.booking.end_time = time(18)
        self.booking.leaving_date = self.today
        self.booking.save()
        self.assertEqual(staying_counts(self.pg, [self.today])[0]['counts'], [0, 1, 0])

    def test_absence_forms_enforce_order_and_ownership(self):
        self.activate()
        self.client.force_login(self.user)
        response = self.client.post(reverse('my_attendance'), {'booking': self.booking.pk, 'from_date': self.today, 'to_date': self.today, 'from_period': 2, 'to_period': 0})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ResidentAbsence.objects.exists())
        self.client.force_login(self.admin)
        self.client.post(reverse('my_attendance'), {'booking': self.booking.pk, 'from_date': self.today, 'to_date': self.today, 'from_period': 0, 'to_period': 2})
        self.assertFalse(ResidentAbsence.objects.exists())

    def test_attendance_form_preselects_booking_only_when_it_is_the_only_option(self):
        self.activate()
        self.client.force_login(self.user)

        response = self.client.get(reverse('my_attendance'))
        self.assertEqual(response.context['form']['booking'].value(), self.booking.pk)

        second_room = Room.objects.create(pg=self.pg, room_no='2')
        Booking.objects.create(
            user=self.user,
            pg=self.pg,
            room=second_room,
            share_no=1,
            booking_type=Booking.DAYWISE,
            status=Booking.APPROVED,
            joining_date=self.today,
        )
        response = self.client.get(reverse('my_attendance'))
        self.assertIsNone(response.context['form']['booking'].value())

    def test_dashboard_shows_current_absence_even_if_pg_user_flag_is_unset(self):
        self.activate()
        self.user.profile.is_pg_user = False
        self.user.profile.save(update_fields=['is_pg_user'])
        current_absence = ResidentAbsence.objects.create(
            booking=self.booking,
            from_date=self.today,
            to_date=self.today,
        )
        ResidentAbsence.objects.create(
            booking=self.booking,
            from_date=self.today + timedelta(days=1),
            to_date=self.today + timedelta(days=1),
        )
        ResidentAbsence.objects.create(
            booking=self.booking,
            from_date=self.today - timedelta(days=1),
            to_date=self.today - timedelta(days=1),
        )
        self.client.force_login(self.user)

        response = self.client.get(reverse('dashboard'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Ongoing absence')
        self.assertContains(response, self.pg.name)
        self.assertEqual(
            list(response.context['ongoing_absences'].values_list('pk', flat=True)),
            [current_absence.pk],
        )

    def test_attendance_calendar_renders_month_and_week(self):
        self.activate()
        self.client.force_login(self.admin)
        default_response = self.client.get(
            reverse('dashboard'), {'attendance_date': '2026-12-01'}
        )
        self.assertEqual(default_response.status_code, 200)
        self.assertEqual(default_response.context['attendance_mode'], 'week')
        self.assertEqual(len(default_response.context['attendance_days']), 7)

        today_response = self.client.get(reverse('dashboard'), {'attendance_view': 'week'})
        self.assertEqual(today_response.status_code, 200)
        self.assertContains(today_response, 'class="attendance-day is-today"')
        self.assertContains(today_response, '>Today</span>')

        for mode, count in [('month', 31), ('week', 7)]:
            response = self.client.get(reverse('dashboard'), {'attendance_date': '2026-12-01', 'attendance_view': mode})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context['attendance_mode'], mode)
            self.assertEqual(len(response.context['attendance_days']), count)

    def test_receipt_adds_installments_and_ignores_failed_and_deposit(self):
        first = self.today.replace(day=1)
        Payment.objects.bulk_create([Payment(user=self.user, pg=self.pg, amount=amount, date=self.today, from_date=first, type=kind, status=status) for amount,kind,status in [('3000','fee','success'), ('2500','fee','success'), ('1000','fee','failed'), ('5000','advance','success')]])
        self.assertEqual(_receipt_paid_for_month(self.user, self.pg, first, self.today), Decimal('5500'))

    def test_custom_message_sanitizes_rich_text(self):
        form = MessageForm({'body_html': '<b>Hello</b><img src=x onerror=alert(1)><script>alert(1)</script>'})
        self.assertTrue(form.is_valid())
        self.assertNotIn('<script', form.cleaned_data['body_html'])
        self.assertNotIn('onerror', form.cleaned_data['body_html'])
        self.assertIn('*Hello*', form.message_text)

    def test_custom_sends_are_counted_only_after_manual_confirmation(self):
        self.activate()
        saved = CustomWhatsAppMessage.objects.create(pg=self.pg, body_html='<b>Hello</b>', text='*Hello*')
        self.client.force_login(self.admin)
        url = reverse('pg_whatsapp_management') + '?tab=custom'
        self.assertContains(self.client.get(url), 'Unsent')
        self.assertFalse(CustomWhatsAppSend.objects.exists())
        for unused in range(2):
            self.client.post(url, {'action':'manual', 'message_id':saved.pk, 'booking_id':self.booking.pk})
        self.assertEqual(saved.sends.count(), 2)
        self.assertContains(self.client.get(url), '✓✓')

    @patch('pgadmin.custom_whatsapp.send_cloud_message', side_effect=WhatsAppCloudError('Provider rejected message'))
    @patch('pgadmin.custom_whatsapp.cloud_config_for', return_value=True)
    def test_failed_custom_send_does_not_count(self, config, send):
        self.activate()
        saved = CustomWhatsAppMessage.objects.create(pg=self.pg, body_html='Hello', text='Hello')
        self.client.force_login(self.admin)
        self.client.post(reverse('pg_whatsapp_management') + '?tab=custom', {'action':'send', 'message_id':saved.pk, 'booking_id':self.booking.pk})
        self.assertEqual(saved.sends.count(), 0)

    def test_cloud_phone_country_code(self):
        self.assertEqual(normalize_phone('9876543210'), '919876543210')
        self.assertEqual(normalize_phone('+91 98765 43210'), '919876543210')
        self.assertEqual(normalize_phone('+44 7700 900123'), '447700900123')

    def test_quick_booking_contact_error_is_inline_without_creating_booking(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse('pg_quick_booking', args=[self.pg.slug]), {'booking_type':'future', 'future_phone':'9876543210', 'future_father_phone':'+919876543210'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('father_phone', response.context['contact_errors'])
        self.assertEqual(Booking.objects.count(), 1)

    def test_quick_booking_rejects_identical_parent_numbers(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse('pg_quick_booking', args=[self.pg.slug]), {
            'booking_type': 'future',
            'future_phone': '9876543210',
            'future_father_phone': '9876543212',
            'future_mother_phone': '+919876543212',
        })

        self.assertEqual(response.status_code, 200)
        self.assertIn('mother_phone', response.context['contact_errors'])
        self.assertEqual(Booking.objects.count(), 1)

    def test_custom_message_cannot_send_to_another_pg_booking(self):
        self.activate()
        other_pg = PG.objects.create(name='Unrelated', address='Test')
        saved = CustomWhatsAppMessage.objects.create(pg=other_pg, body_html='Private', text='Private')
        self.client.force_login(self.admin)
        response = self.client.post(reverse('pg_whatsapp_management') + '?tab=custom', {'action':'manual', 'message_id':saved.pk, 'booking_id':self.booking.pk})
        # The project's 404 handler redirects unavailable resources to the dashboard.
        self.assertEqual(response.status_code, 302)
        self.assertFalse(CustomWhatsAppSend.objects.exists())

    @patch('finance.signals.deliver_payment_receipt')
    @patch('finance.views.send_push_to_user')
    def test_quick_payment_returns_accumulated_receipt_total(self, push, receipt):
        self.activate()
        self.client.force_login(self.admin)
        first = self.today.replace(day=1)
        Payment.objects.bulk_create([Payment(user=self.user, pg=self.pg, amount='3000', date=self.today, from_date=first)])
        response = self.client.post(reverse('finance_monthly_quick_payment'), {'user_id':self.user.pk, 'pg':self.pg.pk, 'amount':'2500', 'type':'fee', 'mode':'cash', 'from_date':str(first), 'year':self.today.year, 'month':self.today.month, 'ajax':'1'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Decimal(response.json()['receipt_paid']), Decimal('5500'))
