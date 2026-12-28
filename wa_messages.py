"""The "Message Templates" screen: every automatic WhatsApp message with its
current wording, edited by the tenant's admin.

An edit never touches the template in use. It goes to Meta under a new name,
flagged `activate_when_approved`; when Meta approves it (webhook, sync or the
hourly check) `apply_status` points the tenant's setting at it. Until then,
and after a rejection, the old template keeps sending. Meta also allows
editing an approved template in place, but only once a day, and doesn't say
which text is sent while the edit is reviewed.

Registered from app.py via register_wa_message_routes(app, appmod)."""
import logging
import re
from datetime import datetime, timedelta

from flask import jsonify, request
from flask_jwt_extended import jwt_required

import plans
import wa_standard_templates as wst
from tenancy import current_tenant, current_tenant_id, new_for_tenant, require_module, tenant_query

SYNC_FIELDS = 'id,name,language,status,category,components,rejected_reason'
SYNC_MAX_PAGES = 20
# Meta normally decides within a day; stop asking about forgotten ones.
PENDING_CHECK_DAYS = 30


class SyncError(Exception):
    pass


# ---- which template a message uses -------------------------------------------

def active_name(settings, key):
    entry = wst.CATALOG[key]
    return (getattr(settings, entry['settings_field'], None) if settings else None) or entry['default_name']


def language_for(appmod, settings, name):
    """Language code to send `name` with: the tenant's default, unless the
    template is only known in another language."""
    default = settings.template_language or None
    T = appmod.WhatsAppTemplate
    languages = [row.language for row in T.query.filter_by(tenant_id=settings.tenant_id, name=name)
                 .order_by(T.id.desc())]
    return default if not languages or default in languages else languages[0]


def _current_row(appmod, settings, name):
    T = appmod.WhatsAppTemplate
    rows = T.query.filter_by(tenant_id=settings.tenant_id, name=name).order_by(T.id.desc()).all()
    approved = [r for r in rows if r.status == 'APPROVED'] or rows
    preferred = [r for r in approved if r.language == settings.template_language] or approved
    return preferred[0] if preferred else None


def _candidates(appmod, tenant_id, key):
    T = appmod.WhatsAppTemplate
    return T.query.filter_by(tenant_id=tenant_id, standard_key=key, activate_when_approved=True) \
        .order_by(T.id.desc()).all()


def drop_candidates(appmod, tenant_id, key):
    """Forget wordings waiting to take over `key` (caller commits). Their
    templates stay on Meta; approving them no longer changes anything."""
    for row in _candidates(appmod, tenant_id, key):
        row.activate_when_approved = False


def apply_status(appmod, settings, row):
    """Call after `row.status` changed: an approved new wording takes over."""
    if row.status != 'APPROVED' or not row.activate_when_approved or row.standard_key not in wst.CATALOG:
        return False
    setattr(settings, wst.CATALOG[row.standard_key]['settings_field'], row.name)
    row.activate_when_approved = False
    logging.info('WhatsApp message %s of tenant_id=%s now uses template %s',
                 row.standard_key, settings.tenant_id, row.name)
    return True


def _optional_variables(appmod, settings, key):
    """Variables the template in use already leaves out (one the tenant made
    themselves), so rewording it doesn't have to add them."""
    entry = wst.CATALOG[key]
    row = _current_row(appmod, settings, active_name(settings, key))
    if row is None or entry.get('fixed_order'):
        return []
    body = wst.from_components(key, row.components, row.param_map)['body']
    return [v['key'] for v in entry['variables'] if v['key'] not in wst.placeholders(body)]


# ---- filling variables in ------------------------------------------------------

# Sent when the app has nothing for a variable; Meta refuses an empty value.
_NOT_SET = {'ar': 'غير محدد', 'fr': 'non renseigné'}


def money(amount, currency):
    amount, currency = float(amount or 0), currency or 'USD'
    if currency == 'USD':
        return '${:,.2f}'.format(amount)
    return ('{:,.0f} {}' if amount == int(amount) else '{:,.2f} {}').format(amount, currency)


def _day(value):
    return value.strftime('%Y-%m-%d') if value else ''


def customer_values(customer):
    """What a message can say about a customer. The plan price is what they are
    billed: the plan's price less their own discount."""
    plan = customer.subscription_plan
    return {
        'customer_name': customer.name, 'customer_phone': customer.phone, 'customer_address': customer.address,
        'plan': plan.name if plan else '',
        'plan_price': money(max(float(plan.price or 0) - float(customer.discount or 0), 0), plan.currency)
        if plan else '',
        'start_date': _day(customer.subscription_start_date), 'expiry_date': _day(customer.subscription_expiry_date),
        'balance': '{:.2f}'.format(float(customer.balance or 0)),
    }


def business_values(appmod, tenant_id):
    b = appmod.BusinessSettings.query.filter_by(tenant_id=tenant_id).first()
    name = b.business_name if b else ''
    if not (name or '').strip():
        tenant = appmod.db.session.get(appmod.Tenant, tenant_id)
        name = tenant.name if tenant else ''
    values = {'business_name': name, 'business_phone': b and b.mobile, 'business_address': b and b.address,
              'business_email': b and b.email, 'business_website': b and b.website}
    return {k: _one_line(v) for k, v in values.items()}


def _one_line(value):
    """Meta refuses line breaks, tabs and long runs of spaces inside a value."""
    return ' '.join(str(value if value is not None else '').split())


def _or_not_set(key, value, language):
    text = _one_line(value)
    if key.endswith('_phone') and (language or '').startswith('ar'):
        # Among Arabic words "01 234 567" is displayed as "567 234 01".
        text = re.sub(r'(?<=\d)[ .()-]+(?=\d)', '', text)
    return text if text and text != 'N/A' else _NOT_SET.get((language or '')[:2], 'not set')


def fill_params(appmod, row, own, key, recipient, context):
    """The value of each {{n}} of `row`, a template submitted from the catalog.
    `own`: the message's own values (app._wa_semantic_params), which win
    unless blank."""
    own = {k: v for k, v in own.items() if _one_line(v) not in ('', 'N/A')}
    wanted = [k for k in row.param_map if k not in own]
    values = {}
    if any(k in wst.BUSINESS_VARIABLES for k in wanted):
        values.update(business_values(appmod, row.tenant_id))
    if key.startswith('reseller_'):
        values['reseller_name'] = recipient.name
    elif any(k not in wst.BUSINESS_VARIABLES for k in wanted):
        values.update(customer_values(recipient))
        if context.get('amount') is not None:
            values['bill_amount'] = money(context['amount'], context.get('currency'))
    values.update(own)
    return [_or_not_set(k, values.get(k), row.language) for k in row.param_map]


def fill_business(appmod, tenant_id, text):
    """A "send by hand" text with the business's own details filled in; the
    browser fills in the rest."""
    if not any(k in wst.BUSINESS_VARIABLES for k in wst.placeholders(text)):
        return text
    language = 'ar' if re.search('[\u0600-\u06ff]', text) else 'en'
    for k, v in business_values(appmod, tenant_id).items():
        text = text.replace('{%s}' % k, _or_not_set(k, v, language))
    return text


def _unavailable(business):
    return [k for k, v in business.items() if not v]


# ---- submitting ---------------------------------------------------------------

def _new_name(appmod, tenant_id, key):
    base = '{}_{}'.format(wst.CATALOG[key]['default_name'], datetime.utcnow().strftime('%y%m%d%H%M%S'))
    name, n = base, 2
    while appmod.WhatsAppTemplate.query.filter_by(tenant_id=tenant_id, name=name).first():
        name, n = '{}_{}'.format(base, n), n + 1
    return name


def submit_wording(appmod, settings, key, item, *, language, name=None):
    """Send a wording to Meta as a new template (caller commits). Returns
    (row, None) or (None, plain-language error). The template in use changes
    only when Meta has approved the new one."""
    entry = wst.CATALOG[key]
    header, body, footer = ((item.get(f) or '') for f in ('header', 'body', 'footer'))
    buttons = item.get('buttons') or []
    if not all(isinstance(t, str) for t in (header, body, footer, language)) or not isinstance(buttons, list) \
            or not all(isinstance(b, dict) and isinstance(b.get('text') or '', str) for b in buttons):
        return None, 'The wording must be text.'
    problems = wst.validate_item(key, header, body, footer, buttons,
                                 optional=_optional_variables(appmod, settings, key),
                                 unavailable=_unavailable(business_values(appmod, settings.tenant_id)))
    if not problems and name is not None and not re.fullmatch(r'[a-z0-9_]{1,512}', name):
        problems = ['Template name may only use lowercase letters, numbers and underscores.']
    if not problems and not re.fullmatch(r'[a-z]{2,3}(_[A-Za-z0-9]{2,4})?', language):
        problems = ['Unknown language code "{}".'.format(language[:20])]
    if problems:
        return None, ' '.join(problems)
    name = name or _new_name(appmod, settings.tenant_id, key)
    components, param_map = wst.to_meta_components(
        key, header, body, footer, buttons, base_url=appmod._public_base_url(settings.tenant_id))
    row, meta_error = appmod._create_template_on_meta(
        settings, name, language, entry['category'], components, standard_key=key, param_map=param_map)
    if meta_error:
        return None, meta_error
    drop_candidates(appmod, settings.tenant_id, key)
    row.activate_when_approved = name != active_name(settings, key)
    appmod.db.session.flush()
    apply_status(appmod, settings, row)
    return row, None


# ---- reading statuses back from Meta -------------------------------------------

def sync_templates(appmod, settings):
    """Upsert the tenant's templates from Meta and let approved wordings take
    over (caller commits). Returns how many were read; raises SyncError."""
    base = 'https://graph.facebook.com/{}/{}/message_templates?limit=100'.format(
        settings.api_version or 'v19.0', settings.business_account_id)
    headers = {'Authorization': 'Bearer {}'.format(settings.access_token)}
    url = base + '&fields=' + SYNC_FIELDS
    resp = appmod.requests.get(url, headers=headers, timeout=10)
    if not resp.ok:
        # An API version that doesn't know one of the fields: take the defaults.
        url = base
        resp = appmod.requests.get(url, headers=headers, timeout=10)
    T, seen, synced = appmod.WhatsAppTemplate, set(), 0
    for _ in range(SYNC_MAX_PAGES):
        if not resp.ok:
            raise SyncError(appmod._parse_meta_error(resp))
        page = resp.json()
        for t in page.get('data', []):
            name, language = t.get('name'), t.get('language', 'en')
            if not name:
                continue
            row = T.query.filter_by(tenant_id=settings.tenant_id, name=name, language=language).first()
            if not row:
                row = T(tenant_id=settings.tenant_id, name=name, language=language)
                appmod.db.session.add(row)
            row.category = t.get('category', 'MARKETING')
            row.status = t.get('status', 'PENDING')
            row.components = t.get('components', [])
            row.meta_template_id = t.get('id')
            if row.status in ('APPROVED', 'PENDING'):
                row.rejected_reason = None
            elif not row.rejected_reason and t.get('rejected_reason') not in (None, 'NONE'):
                # Never over the webhook's reason, which is more detailed.
                row.rejected_reason = str(t['rejected_reason'])[:500]
            row.updated_at = datetime.utcnow()
            apply_status(appmod, settings, row)
            synced += 1
        paging = page.get('paging') or {}
        after = (paging.get('cursors') or {}).get('after')
        if not paging.get('next') or not after or after in seen:
            break
        seen.add(after)
        resp = appmod.requests.get(url + '&after=' + after, headers=headers, timeout=10)
    return synced


def check_pending(appmod):
    """Hourly job body: ask Meta about wordings still waiting for approval, so
    a missed webhook (or an app that never subscribed to it) can't leave an
    approved wording unused."""
    T, S = appmod.WhatsAppTemplate, appmod.WhatsAppSettings
    since = datetime.utcnow() - timedelta(days=PENDING_CHECK_DAYS)
    tenant_ids = [tid for (tid,) in appmod.db.session.query(T.tenant_id).filter(
        T.activate_when_approved.is_(True), T.status == 'PENDING', T.created_at >= since).distinct()]
    for tid in tenant_ids:
        try:
            settings = S.query.filter_by(tenant_id=tid).first()
            if not settings or settings.mode != 'api' or not settings.access_token or not settings.business_account_id:
                continue
            sync_templates(appmod, settings)
            appmod.db.session.commit()
        except Exception as exc:
            appmod.db.session.rollback()
            logging.warning('Checking pending WhatsApp templates failed for tenant_id=%s: %s', tid, exc)


# ---- the screen ----------------------------------------------------------------

def _wording(key, row):
    view = wst.from_components(key, row.components, row.param_map)
    view.update(id=row.id, name=row.name, language=row.language, category=row.category, status=row.status,
                rejected_reason=wst.plain_reason(row.rejected_reason)
                if row.status not in ('APPROVED', 'PENDING') else None,
                submitted_at=row.created_at.strftime('%Y-%m-%dT%H:%M:%SZ') if row.created_at else None)
    return view


def _with_business(variable, business):
    """Show the business's real details as the example; one it hasn't filled in
    can't be picked."""
    if variable['key'] in business:
        variable.update(example=business[variable['key']], available=bool(business[variable['key']]))
    return variable


def message_view(appmod, settings, key, business, item=None):
    item = dict(item or next(i for i in wst.catalog_view() if i['key'] == key))
    default = {f: item.pop(f) for f in ('header', 'body', 'footer', 'buttons')}
    row = _current_row(appmod, settings, active_name(settings, key)) if settings else None
    pending = _candidates(appmod, settings.tenant_id, key)[:1] if settings else []
    optional = _optional_variables(appmod, settings, key) if settings else []
    item.update(name=active_name(settings, key), default=default,
                variables=[wst.describe(v['key'], required=v['key'] not in optional, example=wst.sample(key, v['key']),
                                        group='reseller' if key.startswith('reseller_') and v['key'] == 'balance'
                                        else None) for v in item['variables']]
                + [_with_business(wst.describe(k, required=False, example=wst.sample(key, k)), business)
                   for k in wst.extra_variables(key)],
                current=_wording(key, row) if row else None,
                pending=_wording(key, pending[0]) if pending else None)
    return item


def manual_view(settings, field, business):
    entry = wst.MANUAL_MESSAGES[field]
    return {'field': field, 'label': entry['label'], 'when': entry['when'], 'default': entry['default'],
            'variables': [_with_business(wst.describe(k, required=required, example=wst.manual_sample(k)), business)
                          for k, required in wst.manual_variables(field)],
            'text': (getattr(settings, field, None) if settings else None) or entry['default']}


def register_wa_message_routes(app, appmod):
    db = appmod.db

    def own_settings():
        return tenant_query(appmod.WhatsAppSettings).first()

    def own_business():
        return business_values(appmod, current_tenant_id())

    def blocked_reason(settings):
        if not plans.limits(current_tenant().plan)["whatsapp_api"]:
            return 'Automatic WhatsApp messages need an upgraded plan.', 402
        if not settings or settings.mode != 'api' or not settings.access_token or not settings.business_account_id:
            return 'Connect WhatsApp (Meta Cloud API) first, in the WhatsApp Notifications tab.', 400
        return None, None

    @app.route('/api/whatsapp/messages', methods=['GET'])
    @jwt_required()
    @appmod.admin_required()
    @require_module('whatsapp')
    def wa_messages_list():
        settings, business = own_settings(), own_business()
        messages = [message_view(appmod, settings, i['key'], business, i) for i in wst.catalog_view()]
        reason, _ = blocked_reason(settings)
        return jsonify({
            'mode': settings.mode if settings else 'deeplink',
            'language': (settings.template_language if settings else None) or 'en',
            'can_edit': reason is None,
            'blocked_reason': reason,
            'messages': messages,
            'manual': [manual_view(settings, f, business) for f in wst.MANUAL_MESSAGES],
        }), 200

    @app.route('/api/whatsapp/messages/<key>', methods=['POST'])
    @jwt_required()
    @appmod.admin_required()
    @require_module('whatsapp')
    def wa_message_submit(key):
        if key not in wst.CATALOG:
            return jsonify({'error': 'Unknown message.'}), 404
        settings = own_settings()
        reason, code = blocked_reason(settings)
        if reason:
            return jsonify({'error': reason}), code
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'error': 'The wording is missing.'}), 400
        row, error = submit_wording(appmod, settings, key, data,
                                    language=data.get('language') or settings.template_language or 'en')
        if error:
            db.session.rollback()
            return jsonify({'error': error}), 400
        db.session.commit()
        return jsonify({'message': message_view(appmod, settings, key, own_business())}), 200

    @app.route('/api/whatsapp/messages/<key>/discard', methods=['POST'])
    @jwt_required()
    @appmod.admin_required()
    @require_module('whatsapp')
    def wa_message_discard(key):
        if key not in wst.CATALOG:
            return jsonify({'error': 'Unknown message.'}), 404
        drop_candidates(appmod, current_tenant_id(), key)
        db.session.commit()
        return jsonify({'message': message_view(appmod, own_settings(), key, own_business())}), 200

    @app.route('/api/whatsapp/messages/manual/<field>', methods=['PUT'])
    @jwt_required()
    @appmod.admin_required()
    @require_module('whatsapp')
    def wa_manual_message_save(field):
        if field not in wst.MANUAL_MESSAGES:
            return jsonify({'error': 'Unknown message.'}), 404
        text = (request.get_json(silent=True) or {}).get('text')
        if not isinstance(text, str):
            return jsonify({'error': 'The message cannot be empty.'}), 400
        business = own_business()
        problems = wst.validate_manual(field, text, unavailable=_unavailable(business))
        if problems:
            return jsonify({'error': ' '.join(problems)}), 400
        settings = own_settings()
        if settings is None:
            settings = new_for_tenant(appmod.WhatsAppSettings)
            db.session.add(settings)
        setattr(settings, field, text)
        db.session.commit()
        return jsonify({'message': manual_view(settings, field, business)}), 200
