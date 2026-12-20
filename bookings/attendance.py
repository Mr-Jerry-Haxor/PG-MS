import calendar
from datetime import date, datetime, time, timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from .models import Booking, ResidentAbsence


class AbsenceForm(forms.ModelForm):
    class Meta:
        model = ResidentAbsence
        fields = ['booking', 'from_date', 'from_period', 'to_date', 'to_period']
        widgets = {key: forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}) for key in ('from_date', 'to_date')}

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        bookings = Booking.objects.filter(user=user, status=Booking.APPROVED).exclude(is_advance=True, final_confirmed_at__isnull=True).filter(Q(leaving_date__isnull=True) | Q(leaving_date__gte=timezone.localdate()))
        self.fields['booking'].queryset = bookings
        if not self.is_bound and bookings.count() == 1:
            self.initial['booking'] = bookings.first()
        for field in self.fields.values():
            field.widget.attrs.setdefault('class', 'form-select')

    def clean(self):
        data = super().clean()
        if all(data.get(k) is not None for k in ('from_date', 'to_date', 'from_period', 'to_period')):
            if (data['from_date'], data['from_period']) > (data['to_date'], data['to_period']):
                self.add_error('to_date', 'The end must be on or after the start period.')
            booking = data.get('booking')
            if booking:
                start = booking.joining_date or booking.start_date
                if start and data['from_date'] < start:
                    self.add_error('from_date', 'Absence cannot start before your stay.')
                if booking.leaving_date and data['to_date'] > booking.leaving_date:
                    self.add_error('to_date', 'Absence cannot end after your stay.')
        return data


@login_required
def my_attendance(request):
    if request.method == 'POST' and request.POST.get('cancel'):
        absence = get_object_or_404(ResidentAbsence, pk=request.POST['cancel'], booking__user=request.user)
        absence.delete()
        messages.success(request, 'Absence cancelled.')
        return redirect('my_attendance')
    form = AbsenceForm(request.POST or None, user=request.user)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Absence saved. Both selected meal periods are included.')
        return redirect('my_attendance')
    return render(request, 'bookings/attendance.html', {'form': form, 'absences': ResidentAbsence.objects.filter(booking__user=request.user).select_related('booking__pg')})


def staying_counts(pg, days):
    if not days or not pg:
        return []
    bookings = list(Booking.objects.filter(pg=pg, status__in=[Booking.APPROVED, Booking.COMPLETED]).exclude(is_advance=True, final_confirmed_at__isnull=True).filter(Q(joining_date__lte=days[-1]) | Q(joining_date__isnull=True, start_date__lte=days[-1])).filter(Q(leaving_date__isnull=True) | Q(leaving_date__gte=days[0])))
    absences = list(ResidentAbsence.objects.filter(booking__in=bookings, from_date__lte=days[-1], to_date__gte=days[0]).select_related('booking'))
    result = []
    # Meals are measured at 08:00, 13:00 and 20:00 local time.
    for day in days:
        counts = []
        for period, hour in enumerate((8, 13, 20)):
            present = set()
            away = {a.booking.user_id for a in absences if (a.from_date, a.from_period) <= (day, period) <= (a.to_date, a.to_period)}
            for booking in bookings:
                start = booking.joining_date or booking.start_date
                end = booking.leaving_confirmed_date or booking.leaving_date
                if not start or day < start or (end and day > end):
                    continue
                if booking.booking_type == Booking.DAYWISE:
                    moment = datetime.combine(day, time(hour))
                    if moment < datetime.combine(start, booking.start_time or time.min):
                        continue
                    if end and moment >= datetime.combine(end, booking.end_time or time.max):
                        continue
                if booking.user_id not in away:
                    present.add(booking.user_id)
            counts.append(len(present))
        result.append({'date': day, 'counts': counts})
    return result


def attendance_calendar(request, pg):
    today = timezone.localdate()
    try:
        anchor = date.fromisoformat(request.GET.get('attendance_date', ''))
    except ValueError:
        anchor = today
    mode = 'month' if request.GET.get('attendance_view') == 'month' else 'week'
    if mode == 'week':
        start = anchor - timedelta(days=anchor.weekday())
        days = [start + timedelta(days=i) for i in range(7)]
        previous, following = start - timedelta(days=7), start + timedelta(days=7)
    else:
        start = anchor.replace(day=1)
        days = [start + timedelta(days=i) for i in range(calendar.monthrange(start.year, start.month)[1])]
        previous = (start - timedelta(days=1)).replace(day=1)
        following = (days[-1] + timedelta(days=1)).replace(day=1)
    return {'attendance_start': days[0], 'attendance_end': days[-1], 'attendance_first_column': days[0].isoweekday(), 'attendance_days': staying_counts(pg, days), 'attendance_mode': mode, 'attendance_anchor': anchor, 'attendance_previous': previous, 'attendance_next': following, 'attendance_today': today}
