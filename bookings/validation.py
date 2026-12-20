import re


def contact_key(value):
    digits = re.sub(r'\D', '', value or '')
    if digits.startswith('00'):
        digits = digits[2:]
    return '91' + digits if len(digits) == 10 else digits


def parent_contact_errors(data):
    own = {contact_key(data.get(key)) for key in ('phone', 'whatsapp_number')} - {''}
    errors = {
        field: f"Please provide the {parent}'s phone number, not your phone number or WhatsApp number."
        for field, parent in [('father_phone', 'father'), ('mother_phone', 'mother')]
        if contact_key(data.get(field)) in own
    }
    father_phone = contact_key(data.get('father_phone'))
    mother_phone = contact_key(data.get('mother_phone'))
    if father_phone and father_phone == mother_phone:
        message = "Mother's phone number must be different from the father's phone number."
        if 'mother_phone' in errors:
            errors['mother_phone'] = f"{errors['mother_phone']} {message}"
        else:
            errors['mother_phone'] = message
    return errors


def application_completion_errors(app):
    if app is None:
        return ['Complete the resident application first.']
    from .application_forms import ResidentApplicationForm
    data = {name: getattr(app, name, '') for name in ResidentApplicationForm._meta.fields}
    form = ResidentApplicationForm(data, instance=app)
    form.is_valid()
    errors = [f'{form.fields[key].label or key}: {error}' for key, values in form.errors.items() for error in values]
    if not app.selfie_url or not app.aadhaar_file_url:
        errors.append('Selfie and Aadhaar document are required.')
    if not all([app.decl_valuables, app.decl_notice, app.decl_deposit, app.decl_truth]):
        errors.append('Accept the application declarations.')
    return errors
