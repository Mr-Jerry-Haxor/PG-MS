from html import escape
from html.parser import HTMLParser
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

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
                CustomWhatsAppSend.objects.create(message=saved, booking=booking, by_user=request.user, method='manual')
                messages.success(request, 'Send recorded from your confirmation.')
            elif request.POST['action'] == 'send' and cloud_enabled:
                try:
                    media_id = upload_cloud_image(pg, saved.image) if saved.image else ''
                    sent = send_cloud_message(pg=pg, to=phone, text=saved.text, section='whatsapp_messages', sent_by=request.user, media_id=media_id)
                    CustomWhatsAppSend.objects.create(message=saved, booking=booking, by_user=request.user, method='cloud', provider_message=sent)
                    messages.success(request, 'Custom message sent.')
                except WhatsAppCloudError as exc:
                    messages.error(request, str(exc))
            return redirect(reverse('pg_whatsapp_management') + f'?pg={pg.pk}&tab=custom')
    bookings = Booking.objects.filter(pg=pg, status__in=[Booking.APPROVED, Booking.COMPLETED]).select_related('application', 'user', 'room')
    counts = dict(CustomWhatsAppSend.objects.filter(message=current).values('booking_id').annotate(total=Count('pk')).values_list('booking_id', 'total')) if current else {}
    rows = []
    for booking in bookings:
        app = getattr(booking, 'application', None)
        phone = normalize_phone((app.whatsapp_number or app.phone) if app else '')
        rows.append({'booking': booking, 'name': app.name if app else booking.user.get_full_name(), 'phone': phone, 'count': counts.get(booking.pk, 0), 'url': 'https://wa.me/' + phone + '?' + urlencode({'text': current.text if current else ''})})
    editor_parser = MessageParser()
    editor_parser.feed(form['body_html'].value() or '')
    return render(request, 'pgadmin/whatsapp_custom.html', {'pg': pg, 'editor_html': ''.join(editor_parser.html), 'form': form, 'current': current, 'rows': rows, 'cloud_enabled': cloud_enabled})
