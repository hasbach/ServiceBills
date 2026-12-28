"""Standard WhatsApp message templates a tenant can submit to Meta in one go,
with wording they can edit while the variables the platform fills stay
enforced (FR-015..FR-015d). See specs/001-whatsapp-auto-connect/research.md R-8.

Text uses named placeholders ({customer_name}). On submit the body is
renumbered to Meta's positional {{1}}..{{n}} in order of appearance and the
resulting `param_map` (semantic key per position) is stored on the
WhatsAppTemplate row, so send_whatsapp_message can fill the right values
wherever the tenant moved them.

`variables` lists each template's body variables in the platform's legacy
send order -- tests/test_whatsapp_standard_templates.py pins them against
app._wa_semantic_params so the catalog can't drift from the send path.

On top of those, a message may use any of `extra_variables(key)`: details the
app holds about the person or the business (EXTRAS). They are never required
and are filled at send time by wa_messages.fill_params.
"""
import re

BODY_MAX = 1024
HEADER_MAX = 60
FOOTER_MAX = 60
BUTTON_TEXT_MAX = 25

_PLACEHOLDER = re.compile(r'\{([a-z_]+)\}')
_META_VARIABLE = re.compile(r'\{\{\s*(\d+)\s*\}\}')
_SIDE_BY_SIDE = re.compile(r'(\{[a-z_]+\})\s*(\{[a-z_]+\})')

_LABELS = {
    'customer_name': 'Customer name',
    'amount': 'Amount',
    'balance': 'Balance',
    'plan': 'Plan',
    'expiry_date': 'Expiry date',
    'pay_token': 'Payment link',
    'customer': 'Customer',
    'message': 'Message',
    'location': 'Location',
    'eta': 'Estimated time',
    'pay_url': 'Payment link',
    'bill_amount': 'Amount to pay',
    'customer_phone': 'Customer phone',
    'customer_address': 'Customer address',
    'plan_price': 'Plan price',
    'start_date': 'Start date',
    'reseller_name': 'Reseller name',
    'business_name': 'Business name',
    'business_phone': 'Business phone',
    'business_address': 'Business address',
    'business_email': 'Business email',
    'business_website': 'Business website',
}

# Variables a message can use beyond its own, with the sample Meta's reviewers
# see. Contact and account details only: notes, logins and internal costs stay out.
_CUSTOMER_EXTRAS = {
    'customer_name': 'Ali', 'customer_phone': '96170123456', 'customer_address': 'Hamra, Beirut',
    'plan': 'Fiber 50', 'plan_price': '$25.00', 'start_date': '2026-11-01', 'expiry_date': '2026-12-01',
    'balance': '25.00',
}
_BUSINESS_EXTRAS = {
    'business_name': 'My Business', 'business_phone': '01 234 567', 'business_address': 'Main Street, Beirut',
    'business_email': 'info@example.com', 'business_website': 'www.example.com',
}
_BILL_EXTRAS = {'bill_amount': '$25.00'}
_RESELLER_EXTRAS = {'reseller_name': 'Samir'}
_SAMPLES = {'amount': '25.00', 'pay_url': 'https://example.com/pay?token=...',
            **_CUSTOMER_EXTRAS, **_BUSINESS_EXTRAS, **_BILL_EXTRAS, **_RESELLER_EXTRAS}
BUSINESS_VARIABLES = tuple(_BUSINESS_EXTRAS)
# Where the "Add variable" list shows each one; the rest belong to the message.
_GROUPS = {**{k: 'customer' for k in _CUSTOMER_EXTRAS}, **{k: 'business' for k in _BUSINESS_EXTRAS},
           **{k: 'reseller' for k in _RESELLER_EXTRAS}}


def _vars(*keys):
    return [{'key': k, 'label': _LABELS[k]} for k in keys]


CATALOG = {
    'payment_paid': {
        'label': 'Payment received', 'when': 'When a payment is marked as paid',
        'settings_field': 'template_payment_paid', 'default_name': 'payment_confirmation',
        'category': 'UTILITY',
        'body': 'Dear {customer_name}, we have received your payment of ${amount}. '
                'Your current balance is ${balance}. Thank you!',
        'variables': _vars('customer_name', 'amount', 'balance'),
        'sample_values': {'customer_name': 'Ali', 'amount': '25.00', 'balance': '0.00'},
    },
    'subscription_created': {
        'label': 'New subscription', 'when': 'When a customer gets a new subscription',
        'settings_field': 'template_subscription_created', 'default_name': 'subscription_created',
        'category': 'UTILITY',
        'body': 'Welcome {customer_name}! Your {plan} subscription is active until {expiry_date}. '
                'Current balance: ${balance}. Thank you for choosing us.',
        'variables': _vars('customer_name', 'plan', 'expiry_date', 'balance'),
        'sample_values': {'customer_name': 'Ali', 'plan': 'Fiber 50', 'expiry_date': '2026-12-01',
                          'balance': '25.00'},
    },
    'subscription_renewed': {
        'label': 'Subscription renewed', 'when': 'When a subscription is renewed',
        'settings_field': 'template_subscription_renewed', 'default_name': 'subscription_renewal',
        'category': 'UTILITY',
        'body': 'Dear {customer_name}, your {plan} subscription has been renewed until {expiry_date}. '
                'Current balance: ${balance}. Thank you!',
        'variables': _vars('customer_name', 'plan', 'expiry_date', 'balance'),
        'sample_values': {'customer_name': 'Ali', 'plan': 'Fiber 50', 'expiry_date': '2026-12-01',
                          'balance': '0.00'},
    },
    'payment_reminder': {
        'label': 'Payment reminder', 'when': 'When you send a reminder from Subscriptions',
        'settings_field': 'template_payment_reminder', 'default_name': 'payment_reminder',
        'category': 'UTILITY',
        'body': 'Dear {customer_name}, this is a friendly reminder that your subscription payment is due. '
                'Balance: ${balance}. Expiry date: {expiry_date}. Thank you!',
        'variables': _vars('customer_name', 'balance', 'expiry_date'),
        'sample_values': {'customer_name': 'Ali', 'balance': '25.00', 'expiry_date': '2026-12-01'},
    },
    'current_balance': {
        'label': 'Current balance', 'when': 'When you send a balance from Subscriptions',
        'settings_field': 'template_current_balance', 'default_name': 'current_balance',
        'category': 'UTILITY',
        'body': 'Dear {customer_name}, your current balance is ${balance}. '
                'Your subscription expires on {expiry_date}. Thank you!',
        'variables': _vars('customer_name', 'balance', 'expiry_date'),
        'sample_values': {'customer_name': 'Ali', 'balance': '25.00', 'expiry_date': '2026-12-01'},
    },
    'payment_link': {
        'label': 'Payment link', 'when': 'When a customer is sent an online payment link',
        # The URL button's {{1}} is filled from the same first send param, so
        # the body must have no variables (see send_whatsapp_message).
        'settings_field': 'template_payment_link', 'default_name': 'payment_link',
        'category': 'UTILITY',
        'body': 'Hello, you can pay your subscription securely online with the button below. Thank you!',
        'variables': [],
        'button_variables': _vars('pay_token'),
        'buttons': [{'type': 'URL', 'text': 'Pay now'}],
        'sample_values': {'pay_token': 'sample-token'},
    },
    'forward_alert': {
        'label': 'Customer needs help', 'when': 'To your team, when the AI agent hands a chat over',
        # Sent by cs_agent_tools.escalate_to_human with fixed-order params, so
        # the variables may not be reordered.
        'settings_field': 'template_forward_alert', 'default_name': 'customer_reply_alert',
        'category': 'UTILITY', 'fixed_order': True,
        'body': 'Customer {customer} needs help: {message}. Please reply from the inbox.',
        'variables': _vars('customer', 'message'),
        'sample_values': {'customer': 'Ali (96170123456)', 'message': 'No internet since morning'},
    },
    'forward_keepalive': {
        'label': 'Daily check-in', 'when': 'To your forwarding number, once a day',
        'settings_field': 'template_forward_keepalive', 'default_name': 'daily_checkin',
        'category': 'UTILITY',
        'body': 'Daily check-in from your customer service system. '
                'Please reply to keep notifications active.',
        'variables': [],
        'sample_values': {},
    },
    'bulk_outage': {
        'label': 'Outage notice', 'when': 'When you send an outage message to many customers',
        'settings_field': 'template_bulk_outage', 'default_name': 'outage_alert',
        'category': 'UTILITY',
        'body': 'Service notice: {message}. We apologise for the inconvenience.',
        'variables': _vars('message'),
        'sample_values': {'message': 'There is an outage in your area, our team is working on it'},
    },
    'bulk_maintenance': {
        'label': 'Maintenance notice', 'when': 'When you announce maintenance to many customers',
        'settings_field': 'template_bulk_maintenance', 'default_name': 'maintenance_alert',
        'category': 'UTILITY',
        'body': 'Scheduled maintenance in {location}. Estimated time: {eta}. Thank you for your patience.',
        'variables': _vars('location', 'eta'),
        'sample_values': {'location': 'Hamra', 'eta': '2 hours'},
    },
    'bulk_feature': {
        'label': 'New feature', 'when': 'When you announce something new to many customers',
        'settings_field': 'template_bulk_feature', 'default_name': 'feature_update',
        'category': 'MARKETING',
        'body': 'New from us: {message}. Thank you for being our customer.',
        'variables': _vars('message'),
        'sample_values': {'message': 'faster speeds at the same price'},
    },
    'bulk_offer': {
        'label': 'Special offer', 'when': 'When you send an offer to many customers',
        'settings_field': 'template_bulk_offer', 'default_name': 'special_offer',
        'category': 'MARKETING',
        'body': 'Special offer: {message}. Reply to this message to learn more.',
        'variables': _vars('message'),
        'sample_values': {'message': 'one month free on yearly plans'},
    },
    'reseller_credit_added': {
        'label': 'Reseller: credit added', 'when': 'To a reseller, when you add credit to their account',
        'settings_field': 'template_reseller_credit_added', 'default_name': 'reseller_credit_added',
        'category': 'UTILITY',
        'body': 'Hello, ${amount} was added to your reseller account. Your balance is now ${balance}. Thank you!',
        'variables': _vars('amount', 'balance'),
        'sample_values': {'amount': '100.00', 'balance': '250.00'},
    },
    'reseller_discount_applied': {
        'label': 'Reseller: discount applied', 'when': 'To a reseller, when you apply a discount',
        'settings_field': 'template_reseller_discount_applied', 'default_name': 'reseller_discount_applied',
        'category': 'UTILITY',
        'body': 'Hello, a discount of ${amount} was applied to your reseller account. '
                'Your balance is now ${balance}. Thank you!',
        'variables': _vars('amount', 'balance'),
        'sample_values': {'amount': '10.00', 'balance': '260.00'},
    },
    'reseller_customer_renewed': {
        'label': 'Reseller: customer renewed', 'when': 'To a reseller, when one of their customers is renewed',
        'settings_field': 'template_reseller_customer_renewed', 'default_name': 'reseller_customer_renewed',
        'category': 'UTILITY',
        'body': 'Hello, the subscription of your customer {customer_name} was renewed. '
                'Your balance is now ${balance}. Thank you!',
        'variables': _vars('customer_name', 'balance'),
        'sample_values': {'customer_name': 'Ali', 'balance': '225.00'},
    },
    'reseller_payment_collected': {
        'label': 'Reseller: payment received', 'when': 'To a reseller, when you collect a payment from them',
        'settings_field': 'template_reseller_payment_collected', 'default_name': 'reseller_payment_collected',
        'category': 'UTILITY',
        'body': 'Hello, we have received your payment of ${amount}. Your balance is now ${balance}. Thank you!',
        'variables': _vars('amount', 'balance'),
        'sample_values': {'amount': '50.00', 'balance': '0.00'},
    },
}


def extra_variables(key):
    """Keys `key` may use besides its own variables. The two messages to the
    owner's own team have fixed senders, so they get none."""
    if key.startswith('forward_'):
        return []
    extras = list(_RESELLER_EXTRAS) if key.startswith('reseller_') else list(_CUSTOMER_EXTRAS)
    if key == 'payment_link':
        extras = list(_BILL_EXTRAS) + extras
    own = [v['key'] for v in CATALOG[key]['variables']]
    return [k for k in extras + list(_BUSINESS_EXTRAS) if k not in own]


def sample(key, variable):
    return CATALOG[key]['sample_values'].get(variable) or _SAMPLES[variable]


def describe(variable, *, required, example, group=None):
    """One line of the editor's "Add variable" list."""
    return {'key': variable, 'label': _LABELS[variable], 'required': required, 'example': example,
            'group': group or _GROUPS.get(variable, 'message')}


# Texts for the "send by hand" (wa.me) buttons. Unlike Meta templates they are
# plain text the browser fills in, so a variable may be left out, but each
# button only fills the variables listed here: its own, `extras` (sent with
# each customer/payment row as message_fields) and the business's details
# (already filled in by GET /api/whatsapp-settings/deeplink).
_MANUAL_EXTRAS = ['customer_phone', 'customer_address', 'plan', 'plan_price']

MANUAL_MESSAGES = {
    'deeplink_msg_payment': {
        'label': 'Payment received', 'when': 'The WhatsApp button after you record a payment',
        'variables': _vars('customer_name', 'amount'), 'extras': _MANUAL_EXTRAS + ['expiry_date'],
        'default': 'Dear {customer_name}, your payment of ${amount} has been received. Thank you!',
    },
    'deeplink_msg_renewal': {
        'label': 'Subscription renewed', 'when': 'The WhatsApp button after you renew a subscription',
        'variables': _vars('customer_name', 'expiry_date'), 'extras': _MANUAL_EXTRAS,
        'default': 'Dear {customer_name}, your subscription has been renewed until {expiry_date}. Thank you!',
    },
    'deeplink_msg_payment_reminder': {
        'label': 'Payment reminder', 'when': 'The reminder button in Subscriptions',
        'variables': _vars('customer_name', 'balance', 'expiry_date'), 'extras': _MANUAL_EXTRAS,
        'default': 'Dear {customer_name}, this is a friendly reminder that your subscription payment is due. '
                   'Balance: ${balance}. Thank you!',
    },
    'deeplink_msg_current_balance': {
        'label': 'Current balance', 'when': 'The balance button in Subscriptions',
        'variables': _vars('customer_name', 'balance', 'expiry_date'), 'extras': _MANUAL_EXTRAS,
        'default': 'Dear {customer_name}, your current balance is ${balance}. '
                   'Expiry date: {expiry_date}. Thank you!',
    },
    'deeplink_msg_payment_link': {
        'label': 'Payment link', 'when': 'The WhatsApp button when you send a payment link',
        'variables': _vars('customer_name', 'pay_url'), 'required': ['pay_url'],
        'extras': ['bill_amount'] + _MANUAL_EXTRAS + ['expiry_date'],
        'default': 'Hi {customer_name}, here is your payment link: {pay_url}',
    },
}
MANUAL_MAX = 1024


def manual_variables(field):
    """[(variable, required)] a "send by hand" text may use."""
    entry = MANUAL_MESSAGES[field]
    keys = [v['key'] for v in entry['variables']] + entry['extras'] + list(_BUSINESS_EXTRAS)
    return [(k, k in entry.get('required', [])) for k in keys]


def manual_sample(variable):
    return _SAMPLES[variable]


def placeholders(text):
    return _PLACEHOLDER.findall(text or '')


def _missing_details(found, unavailable):
    return ['{%s} is empty in your Business Details. Fill it in there first.' % k
            for k in sorted(set(found)) if k in unavailable]


def validate_item(key, header, body, footer, buttons, optional=(), unavailable=()):
    """Plain-language problems with an edited template; [] when it can be submitted.
    `optional`: variables the tenant's own template already leaves out, so an
    edit of it doesn't have to add them. `unavailable`: business details the
    tenant hasn't filled in, so there is nothing to send for them."""
    entry = CATALOG.get(key)
    if entry is None:
        return ['Unknown standard template "{}".'.format(key)]
    errors = []
    body = body or ''
    required = [v['key'] for v in entry['variables']]
    allowed = required + extra_variables(key)
    found = placeholders(body)
    if not body.strip():
        errors.append('Body cannot be empty.')
    if any('{{' in t or '}}' in t for t in (body, header or '', footer or '')):
        errors.append('Use the named variables instead of {{1}}-style numbers.')
    for k in required:
        if k not in found and k not in optional:
            errors.append('Missing variable {%s}.' % k)
    for k in sorted(set(found)):
        if k not in allowed:
            errors.append('Unknown variable {%s} -- this message can\'t fill it in.' % k)
        elif found.count(k) > 1:
            errors.append('{%s} is used more than once.' % k)
    errors += _missing_details(found, unavailable)
    for left, right in _SIDE_BY_SIDE.findall(body):
        errors.append('Put some words between %s and %s.' % (left, right))
    stripped = body.strip()
    if _PLACEHOLDER.match(stripped):
        errors.append('The body cannot start with a variable -- add some words before it.')
    if re.search(r'\{[a-z_]+\}$', stripped):
        errors.append('The body cannot end with a variable -- add some words after it.')
    if entry.get('fixed_order') and set(found) == set(required) and found != required:
        errors.append('The variables of this template must stay in this order: %s.'
                      % ', '.join('{%s}' % r for r in required))
    if len(body) > BODY_MAX:
        errors.append('Body is too long ({} characters, max {}).'.format(len(body), BODY_MAX))
    for label, text, limit in (('Header', header, HEADER_MAX), ('Footer', footer, FOOTER_MAX)):
        if text:
            if len(text) > limit:
                errors.append('{} is too long ({} characters, max {}).'.format(label, len(text), limit))
            if placeholders(text):
                errors.append('{} cannot contain a variable.'.format(label))
    for btn in buttons or []:
        text = (btn or {}).get('text') or ''
        if not text.strip():
            errors.append('Button text cannot be empty.')
        elif len(text) > BUTTON_TEXT_MAX:
            errors.append('Button text is too long (max {} characters).'.format(BUTTON_TEXT_MAX))
    return errors


def to_meta_components(key, header, body, footer, buttons, *, base_url):
    """Meta template components + param_map for a validated item."""
    entry = CATALOG[key]
    order = []

    def number(match):
        order.append(match.group(1))
        return '{{%d}}' % len(order)

    components = []
    if header:
        components.append({'type': 'HEADER', 'format': 'TEXT', 'text': header})
    body_comp = {'type': 'BODY', 'text': _PLACEHOLDER.sub(number, body)}
    if order:
        body_comp['example'] = {'body_text': [[sample(key, k) for k in order]]}
    components.append(body_comp)
    if footer:
        components.append({'type': 'FOOTER', 'text': footer})
    if entry.get('buttons'):
        meta_buttons = []
        for i, default in enumerate(entry['buttons']):
            edited = (buttons or [])[i] if i < len(buttons or []) else {}
            text = (edited or {}).get('text') or default['text']
            if default['type'] == 'URL':
                url = base_url.rstrip('/') + '/pay?token='
                meta_buttons.append({'type': 'URL', 'text': text, 'url': url + '{{1}}',
                                     'example': [url + sample(key, 'pay_token')]})
        components.append({'type': 'BUTTONS', 'buttons': meta_buttons})
    return components, order


def from_components(key, components, param_map):
    """A template's Meta components as editable wording with named variables.

    A template the tenant made themselves has no param_map: its {{1}}..{{n}}
    are filled in the platform's fixed order, which is the catalog's variable
    order. `unsupported` lists, in plain words, the parts this wording can't
    carry (media header, extra buttons)."""
    entry = CATALOG[key]
    names = param_map if isinstance(param_map, list) else [v['key'] for v in entry['variables']]

    def name(match):
        n = int(match.group(1))
        return '{%s}' % names[n - 1] if 1 <= n <= len(names) else match.group(0)

    out = {'header': '', 'body': '', 'footer': '',
           'buttons': [{'type': b['type'], 'text': b['text']} for b in entry.get('buttons', [])]}
    unsupported = []
    for comp in components or []:
        if not isinstance(comp, dict):
            continue
        ctype = str(comp.get('type') or '').upper()
        text = comp.get('text') or ''
        if ctype == 'HEADER':
            fmt = str(comp.get('format') or 'TEXT').upper()
            if fmt != 'TEXT':
                unsupported.append('the {} at the top'.format(
                    {'IMAGE': 'picture', 'VIDEO': 'video', 'DOCUMENT': 'document'}.get(fmt, fmt.lower())))
            elif _META_VARIABLE.search(text):
                unsupported.append('the header, because it holds a variable')
            else:
                out['header'] = text
        elif ctype == 'BODY':
            out['body'] = _META_VARIABLE.sub(name, text)
        elif ctype == 'FOOTER':
            out['footer'] = text
        elif ctype == 'BUTTONS':
            extra = 0
            url_slots = [i for i, b in enumerate(out['buttons']) if b['type'] == 'URL']
            for btn in comp.get('buttons') or []:
                if (url_slots and str(btn.get('type') or '').upper() == 'URL'
                        and _META_VARIABLE.search(btn.get('url') or '')):
                    out['buttons'][url_slots.pop(0)]['text'] = btn.get('text') or ''
                else:
                    extra += 1
            if extra:
                unsupported.append('its button' if extra == 1 else 'its {} buttons'.format(extra))
    out['unsupported'] = unsupported
    return out


def validate_manual(field, text, unavailable=()):
    """Plain-language problems with a "send by hand" text; [] when it is fine."""
    entry = MANUAL_MESSAGES[field]
    allowed = [k for k, _ in manual_variables(field)]
    found = placeholders(text)
    errors = []
    if not (text or '').strip():
        errors.append('The message cannot be empty.')
    for k in entry.get('required', []):
        if k not in found:
            errors.append('Missing variable {%s}.' % k)
    for k in sorted(set(found)):
        if k not in allowed:
            errors.append('Unknown variable {%s} -- this message can\'t fill it in.' % k)
        elif found.count(k) > 1:
            errors.append('{%s} is used more than once.' % k)
    errors += _missing_details(found, unavailable)
    if len(text or '') > MANUAL_MAX:
        errors.append('The message is too long ({} characters, max {}).'.format(len(text), MANUAL_MAX))
    return errors


# Meta's rejection codes (message_template_status_update webhook reference).
_REJECTION_REASONS = {
    'ABUSIVE_CONTENT': 'Meta says the text breaks its content policy.',
    'PROMOTIONAL': 'Meta says the text breaks its content policy.',
    'SCAM': 'Meta says the text breaks its content policy.',
    'INCORRECT_CATEGORY': "Meta says the text doesn't fit this type of message. "
                          "Keep it about the customer's account, without offers.",
    'TAG_CONTENT_MISMATCH': "Meta says the text doesn't fit this type of message. "
                            "Keep it about the customer's account, without offers.",
    'INVALID_FORMAT': 'Meta says the format is wrong. Check that there are words between the variables.',
}


def plain_reason(reason):
    """Meta's rejection code in plain words; its own sentences pass through."""
    if not reason or reason == 'NONE':
        return None
    return _REJECTION_REASONS.get(reason, reason)


def catalog_view():
    """Catalog as sent to the editor (no server-only fields)."""
    out = []
    for key, entry in CATALOG.items():
        out.append({
            'key': key,
            'label': entry['label'],
            'when': entry['when'],
            'name': entry['default_name'],
            'settings_field': entry['settings_field'],
            'category': entry['category'],
            'header': None,
            'body': entry['body'],
            'footer': None,
            'buttons': [{'type': b['type'], 'text': b['text']} for b in entry.get('buttons', [])],
            'variables': entry['variables'],
            'button_variables': entry.get('button_variables', []),
            'fixed_order': bool(entry.get('fixed_order')),
        })
    return out
