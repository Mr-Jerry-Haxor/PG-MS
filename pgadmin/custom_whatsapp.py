from html import escape
from html.parser import HTMLParser
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from bookings.models import Booking
from .models import CustomWhatsAppMessage, CustomWhatsAppSend
from .whatsapp_cloud import cloud_config_for, normalize_phone, send_cloud_message, upload_cloud_image, WhatsAppCloudError


class MessageParser(HTMLParser):
    markers = {'b': '*', 'strong': '*', 'i': '_', 'em': '_', 's': '~', 'strike': '~'}
    allowed = {'b', 'strong', 'i', 'em', 's', 'strike', 'p', 'div', 'br', 'ul', 'ol', 'li'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.html, self.text = [], []

    def handle_starttag(self, tag, attrs):
        if tag in self.allowed:
            self.html.append('<' + tag + '>')
        if tag in ('p', 'div', 'br', 'li'):
            self.text.append('\n' + ('• ' if tag == 'li' else ''))
        self.text.append(self.markers.get(tag, ''))

    def handle_endtag(self, tag):
        if tag in self.allowed and tag != 'br':
            self.html.append('</' + tag + '>')
        self.text.append(self.markers.get(tag, ''))
        if tag in ('p', 'div', 'li'):
            self.text.append('\n')

    def handle_data(self, data):
        self.html.append(escape(data))
        self.text.append(data)


class MessageForm(forms.Form):
    body_html = forms.CharField(widget=forms.HiddenInput(), max_length=20000)
    image = forms.ImageField(required=False)

    def clean_body_html(self):
        parser = MessageParser()
        parser.feed(self.cleaned_data['body_html'])
        self.message_text = ''.join(parser.text).strip()
        if not self.message_text or len(self.message_text) > 4096:
            raise forms.ValidationError('Enter a message of up to 4096 characters.')
        return ''.join(parser.html)

    def clean_image(self):
        image = self.cleaned_data.get('image')
        if image and (image.size > 5 * 1024 * 1024 or image.image.format not in ('JPEG', 'PNG')):
            raise forms.ValidationError('Choose a JPEG or PNG image up to 5 MB.')
        if image:
            from uuid import uuid4
            image.name = str(uuid4()) + ('.png' if image.image.format == 'PNG' else '.jpg')
        return image


def custom_context(request, pg):
    current = CustomWhatsAppMessage.objects.filter(pg=pg).first()
    form = MessageForm(initial={'body_html': current.body_html if current else ''})
    cloud_enabled = bool(cloud_config_for(pg, 'whatsapp_messages'))
    sort_by = request.GET.get('sort', 'room_asc')
    if sort_by not in ('joining_date_desc', 'joining_date_asc', 'name_asc', 'name_desc', 'room_asc'):
        sort_by = 'room_asc'
    send_status = request.GET.get('send_status', 'all')
    if send_status not in ('all', 'unsent', 'sent'):
        send_status = 'all'
    booking_status = request.GET.get('booking_status', 'active')
    if booking_status not in ('active', 'all'):
        booking_status = 'all'
    try:
        per_page = int(request.GET.get('per_page', 25))
    except (TypeError, ValueError):
        per_page = 25
    if per_page not in (10, 25, 50, 100):
        per_page = 25
    search_query = request.GET.get('search', '')

    if request.method == 'POST':
        if request.POST.get('action') == 'save':
            form = MessageForm(request.POST, request.FILES)
            if form.is_valid():
                if form.cleaned_data.get('image') and len(form.message_text) > 1024:
                    form.add_error('body_html', 'An image caption must be 1024 characters or fewer.')
                else:
                    current = CustomWhatsAppMessage.objects.create(pg=pg, body_html=form.cleaned_data['body_html'], text=form.message_text, image=form.cleaned_data.get('image'))
                    messages.success(request, 'Custom message saved as a new version. Send counts are tracked for this version.')
                    return redirect(reverse('pg_whatsapp_management') + f'?pg={pg.pk}&tab=custom')
        elif request.POST.get('action') in ('send', 'manual'):
            saved = get_object_or_404(CustomWhatsAppMessage, pk=request.POST.get('message_id'), pg=pg)
            booking = get_object_or_404(Booking, pk=request.POST.get('booking_id'), pg=pg, status__in=[Booking.APPROVED, Booking.COMPLETED])
            app = getattr(booking, 'application', None)
            phone = normalize_phone((app.whatsapp_number or app.phone) if app else '')
            if not phone:
                messages.error(request, 'This tenant has no WhatsApp number.')
            elif request.POST['action'] == 'manual' and not cloud_enabled and not saved.image:
                already_recorded = CustomWhatsAppSend.objects.filter(
                    message=saved, booking=booking, method='manual'
                ).exists()
                if already_recorded:
                    messages.info(request, 'This custom message is already marked as sent for this tenant.')
                else:
                    CustomWhatsAppSend.objects.create(
                        message=saved, booking=booking, by_user=request.user, method='manual'
                    )
                    messages.success(request, 'Custom message marked as sent.')
            elif request.POST['action'] == 'send' and cloud_enabled:
                try:
                    media_id = upload_cloud_image(pg, saved.image) if saved.image else ''
                    sent = send_cloud_message(pg=pg, to=phone, text=saved.text, section='whatsapp_messages', sent_by=request.user, media_id=media_id)
                    CustomWhatsAppSend.objects.create(message=saved, booking=booking, by_user=request.user, method='cloud', provider_message=sent)
                    messages.success(request, 'Custom message sent.')
                except WhatsAppCloudError as exc:
                    messages.error(request, str(exc))
            query = request.GET.copy()
            query['pg'] = str(pg.pk)
            query['tab'] = 'custom'
            return redirect(f'{reverse("pg_whatsapp_management")}?{query.urlencode()}')

    recipients = []
    if current:
        bookings = Booking.objects.filter(
            pg=pg,
            status__in=[Booking.APPROVED, Booking.COMPLETED],
        ).select_related('application', 'user', 'room')
        all_bookings = list(bookings)
        counts = dict(
            CustomWhatsAppSend.objects.filter(
                message=current,
                booking_id__in=[booking.pk for booking in all_bookings],
            ).values('booking_id').annotate(total=Count('pk')).values_list('booking_id', 'total')
        )
        for booking in all_bookings:
            app = getattr(booking, 'application', None)
            phone = normalize_phone((app.whatsapp_number or app.phone) if app else '')
            recipients.append({
                'id': booking.pk,
                'name': (app.name if app and app.name else booking.user.get_full_name()) or booking.user.username,
                'email': booking.user.email,
                'room_no': booking.room.room_no if booking.room else '—',
                'bed_no': booking.share_no or '—',
                'joining_date': booking.joining_date.isoformat() if booking.joining_date else '',
                'is_active': (
                    booking.status == Booking.APPROVED
                    and (not booking.leaving_date or booking.leaving_date >= timezone.localdate())
                ),
                'phone': phone,
                'count': counts.get(booking.pk, 0),
                'url': 'https://wa.me/' + phone + '?' + urlencode({'text': current.text}),
            })

    editor_parser = MessageParser()
    editor_parser.feed(form['body_html'].value() or '')
    return render(request, 'pgadmin/whatsapp_custom.html', {
        'pg': pg,
        'editor_html': ''.join(editor_parser.html),
        'form': form,
        'current': current,
        'recipients': recipients,
        'sort_by': sort_by,
        'send_status': send_status,
        'booking_status': booking_status,
        'per_page': per_page,
        'search_query': search_query,
        'cloud_enabled': cloud_enabled,
    })
