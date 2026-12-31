"""Who expires today and tomorrow on each upstream and what renewing them costs,
from the upstream portals' own pages where possible. See
docs/superpowers/specs/2026-12-30-upstream-expiry-costs-design.md.

Every figure says where it came from:
- users: the upstream's own list (UpstreamSubscriber, at most READ_FRESH old),
  else the customers linked to that upstream in ServiceBills;
- cost: the price on the upstream's page (the subscriber's own, or its plan's,
  or that of the upstream plan the ServiceBills plan is linked to), else the
  cost typed in ServiceBills (customer's cost override, then plan cost).
A user with neither is counted as "without a cost", never as free.

This is a forecast. It writes no payment and no ledger entry, so the profit
reports (which count balance top-ups) are not touched or counted twice.
"""
import logging
import threading
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from types import SimpleNamespace

import fx
import modules
import upstream_list
from upstream_list import norm

# The daily read runs once a day, so allow a day plus some slack.
READ_FRESH = timedelta(hours=26)
# A 'running' row older than this belongs to a process that died.
RUN_STALE = timedelta(minutes=15)
_CREDENTIALS = ('product', 'portal_url', 'portal_username', 'portal_password')


# --- Reading -----------------------------------------------------------------

def can_read(provider):
    return (provider.status == 'active' and provider.product in upstream_list.READABLE_PRODUCTS
            and bool(provider.portal_url and provider.portal_username and provider.portal_password))


def is_running(read, now=None):
    return bool(read and read.status == 'running' and read.started_at
                and read.started_at > (now or datetime.utcnow()) - RUN_STALE)


def claim(appmod, tenant_id, provider_id):
    """Mark the provider as being read. False if a read is already running."""
    db, Read = appmod.db, appmod.UpstreamRead
    now = datetime.utcnow()
    if Read.query.filter_by(tenant_id=tenant_id, upstream_provider_id=provider_id).first() is None:
        db.session.add(Read(tenant_id=tenant_id, upstream_provider_id=provider_id, status='never'))
        try:
            db.session.commit()
        except appmod.IntegrityError:
            db.session.rollback()  # another request made the row first
    # One UPDATE decides, so two presses at once can't both start a read.
    won = Read.query.filter(
        Read.tenant_id == tenant_id, Read.upstream_provider_id == provider_id,
        db.or_(Read.status != 'running', Read.started_at.is_(None), Read.started_at <= now - RUN_STALE),
    ).update({'status': 'running', 'started_at': now}, synchronize_session=False)
    db.session.commit()
    return bool(won)


def read_provider(appmod, tenant_id, provider_id):
    """Read one claimed provider's list and store it. Never raises."""
    db = appmod.db
    try:
        provider = appmod.UpstreamProvider.query.filter_by(id=provider_id, tenant_id=tenant_id).first()
        read = appmod.UpstreamRead.query.filter_by(tenant_id=tenant_id, upstream_provider_id=provider_id).first()
        if provider is None or read is None:
            return
        # Plain values only: no DB connection may be held during browser work.
        target = SimpleNamespace(id=provider.id, plan_column=read.plan_column, cost_column=read.cost_column,
                                 **{k: getattr(provider, k) for k in _CREDENTIALS})
        usernames = [u for (u,) in db.session.query(appmod.Customer.upstream_username).filter(
            appmod.Customer.tenant_id == tenant_id, appmod.Customer.upstream_provider_id == provider_id,
            appmod.Customer.upstream_username.isnot(None)) if u]
        settings = appmod.BusinessSettings.query.filter_by(tenant_id=tenant_id).first()
        today = datetime.now(appmod._zone_for(settings)).date()
        db.session.rollback()
        appmod._upstream_sync_semaphore.acquire()  # one browser at a time, shared with the status sync
        try:
            # The wait for the browser doesn't count towards RUN_STALE.
            appmod.UpstreamRead.query.filter_by(tenant_id=tenant_id, upstream_provider_id=provider_id).update(
                {'started_at': datetime.utcnow()}, synchronize_session=False)
            db.session.commit()
            ok, result = upstream_list.list_subscribers(target, usernames, today)
        finally:
            appmod._upstream_sync_semaphore.release()
        _store(appmod, tenant_id, target, ok, result)
    except Exception:
        logging.exception('Upstream list read failed for provider %s (tenant %s)', provider_id, tenant_id)
        db.session.rollback()
        try:
            appmod.UpstreamRead.query.filter_by(tenant_id=tenant_id, upstream_provider_id=provider_id).update(
                {'status': 'failed', 'last_error': 'scrape_failed'}, synchronize_session=False)
            db.session.commit()
        except Exception:
            db.session.rollback()


def _store(appmod, tenant_id, target, ok, result):
    db = appmod.db
    Sub = appmod.UpstreamSubscriber
    provider = appmod.UpstreamProvider.query.filter_by(id=target.id, tenant_id=tenant_id).first()
    read = appmod.UpstreamRead.query.filter_by(tenant_id=tenant_id, upstream_provider_id=target.id).first()
    if provider is None or read is None:
        return
    if ok and any(getattr(provider, k) != getattr(target, k) for k in _CREDENTIALS):
        ok, result = False, 'provider_changed'  # that list belongs to the old account
    if not ok:
        read.status, read.last_error = 'failed', result
        db.session.commit()
        return
    now = datetime.utcnow()
    Sub.query.filter_by(tenant_id=tenant_id, upstream_provider_id=target.id).delete(synchronize_session=False)
    db.session.bulk_insert_mappings(Sub, [{
        'tenant_id': tenant_id, 'upstream_provider_id': target.id, 'username': s['username'][:150],
        'plan_name': (s['plan'] or '')[:200] or None, 'status': s['status'], 'expiry': s['expiry'],
        'cost': s['cost'], 'currency': s['currency'],
    } for s in {s['username'][:150]: s for s in result['subscribers']}.values()])
    read.status, read.last_error, read.read_at, read.complete = 'ok', None, now, result['complete']
    read.headers = [h[:100] for h in result['headers']]
    # PROradius only shows prices as this month's renewals: keep the last one
    # seen of a plan nobody renewed yet this month.
    read.prices = {**((read.prices or {}) if target.product == 'proradius' else {}), **result['prices']}
    read.plan_column_used, read.cost_column_used = result['plan_column'], result['cost_column']
    # The same three fields, from the same portal, as the per-customer sync.
    by_username = {s['username']: s for s in result['subscribers']}
    for customer in appmod.Customer.query.filter_by(tenant_id=tenant_id, upstream_provider_id=target.id):
        sub = by_username.get(customer.upstream_username)
        if sub:
            customer.upstream_last_status = sub['status']
            if sub['expiry'] is not None:
                customer.upstream_actual_expiry = sub['expiry']
            customer.upstream_last_synced_at = now
    db.session.commit()


def forget_read(appmod, provider):
    """The provider now points at another portal or account: drop what was read
    from the old one. Plan links and picked columns go too, being names from
    there. Does not commit."""
    for model in (appmod.UpstreamSubscriber, appmod.UpstreamPlanLink, appmod.UpstreamRead):
        model.query.filter_by(tenant_id=provider.tenant_id, upstream_provider_id=provider.id).delete(
            synchronize_session=False)


def read_lists_for_tenant(appmod, tenant_id):
    """The daily job's part: opt-in with the same switch as the status sync."""
    db = appmod.db
    if not modules.is_enabled(db.session.get(appmod.Tenant, tenant_id), 'upstream_sync'):
        return
    settings = appmod.BusinessSettings.query.filter_by(tenant_id=tenant_id).first()
    if not settings or not settings.upstream_sync_automation_enabled:
        return
    for provider_id in [p.id for p in appmod.UpstreamProvider.query.filter_by(tenant_id=tenant_id) if can_read(p)]:
        if claim(appmod, tenant_id, provider_id):
            read_provider(appmod, tenant_id, provider_id)


def spawn_reads(appmod, tenant_id, provider_ids):
    """Read claimed providers in the background, one after the other."""
    def run():
        with appmod.app.app_context():
            for provider_id in provider_ids:
                read_provider(appmod, tenant_id, provider_id)
    if appmod.gevent is not None:
        # Not a pool: a full one would make the button's request wait. The
        # semaphore already keeps it to one browser at a time.
        appmod.gevent.spawn(run)
    else:
        threading.Thread(target=run, daemon=True).start()


# --- Costing -----------------------------------------------------------------

def _plan_prices(read, subscribers):
    """{normalised upstream plan name: (amount, currency)}. A plan whose
    subscribers show different prices has no single price and is left out."""
    seen = defaultdict(set)
    for sub in subscribers:
        if sub.plan_name and sub.cost:
            seen[norm(sub.plan_name)].add((float(sub.cost), sub.currency))
    prices = {name: next(iter(values)) for name, values in seen.items() if len(values) == 1}
    for name, (amount, currency) in ((read.prices if read else None) or {}).items():
        prices[norm(name)] = (amount, currency)
    return prices


def _typed_cost(customer, plan):
    """The cost typed in ServiceBills: (amount, currency) or None. A plan cost of
    0 is the form's default, i.e. nothing typed; a customer override of 0 was."""
    currency = plan.currency if plan else None
    if customer is not None and customer.cost_override is not None:
        return float(customer.cost_override), currency
    if plan is not None and plan.cost and plan.cost > 0:
        return float(plan.cost), currency
    return None


class _Bucket:
    def __init__(self):
        self.users = self.from_upstream = self.from_servicebills = self.without_cost = 0
        self.cost = 0.0

    def add(self, amount, source):
        self.users += 1
        if amount is None:
            self.without_cost += 1
        else:
            self.cost += amount
            if source == 'upstream':
                self.from_upstream += 1
            else:
                self.from_servicebills += 1

    def merge(self, other):
        for key in vars(self):
            setattr(self, key, getattr(self, key) + getattr(other, key))

    def to_dict(self):
        return {**vars(self), 'cost': round(self.cost, 2)}


PERIODS = ('today', 'tomorrow', 'both_days', 'all_active')


def build_summary(appmod, tenant_id, now=None):
    """The dashboard's figures for one tenant. Reads the database only."""
    db = appmod.db
    now = now or datetime.utcnow()
    settings = appmod.BusinessSettings.query.filter_by(tenant_id=tenant_id).first()
    today = appmod._local_day(settings, now)
    tomorrow = today + timedelta(days=1)
    currency = (settings.reporting_currency if settings else None) or 'USD'
    rates, missing_rates = {}, set()

    def convert(money):
        """In the reporting currency, or None when there's no exchange rate."""
        amount, code = money[0], money[1] or currency
        if code not in rates:
            try:
                rates[code] = float(fx.get_rate(tenant_id, code, currency))
            except fx.FxRateMissingError:
                rates[code] = None
        if rates[code] is None:
            missing_rates.add(code)
            return None
        return amount * rates[code]

    providers = appmod.UpstreamProvider.query.filter_by(tenant_id=tenant_id).order_by(
        appmod.UpstreamProvider.name).all()
    plans = {p.id: p for p in appmod.SubscriptionPlan.query.filter_by(tenant_id=tenant_id)}
    reads = {r.upstream_provider_id: r for r in appmod.UpstreamRead.query.filter_by(tenant_id=tenant_id)}
    links, subs, customers = defaultdict(dict), defaultdict(list), defaultdict(list)
    for link in appmod.UpstreamPlanLink.query.filter_by(tenant_id=tenant_id):
        links[link.upstream_provider_id][link.subscription_plan_id] = norm(link.upstream_plan_name)
    for sub in appmod.UpstreamSubscriber.query.filter_by(tenant_id=tenant_id):
        subs[sub.upstream_provider_id].append(sub)
    for c in appmod.Customer.query.filter(appmod.Customer.tenant_id == tenant_id,
                                          appmod.Customer.upstream_provider_id.isnot(None)):
        customers[c.upstream_provider_id].append(c)

    out, totals = [], {p: _Bucket() for p in PERIODS}
    for provider in providers:
        read, linked = reads.get(provider.id), customers[provider.id]
        if provider.status != 'active' and not linked:
            continue
        fresh = bool(read and read.read_at and read.read_at > now - READ_FRESH)
        prices, plan_link = _plan_prices(read, subs[provider.id]), links[provider.id]
        linked_costs = defaultdict(set)  # upstream plan -> typed costs of the plans linked to it
        for plan_id, name in plan_link.items():
            typed = _typed_cost(None, plans.get(plan_id))
            if typed:
                linked_costs[name].add(typed)

        def cost_of(sub, customer):
            plan = plans.get(customer.subscription_plan_id) if customer is not None else None
            if sub is not None and sub.cost:
                return (float(sub.cost), sub.currency), 'upstream'
            if sub is not None and sub.plan_name:
                name = norm(sub.plan_name)
            else:
                name = plan_link.get(plan.id) if plan is not None else None
            if name in prices:
                return prices[name], 'upstream'
            typed = _typed_cost(customer, plan)
            if typed is None and customer is None and len(linked_costs.get(name, ())) == 1:
                typed = next(iter(linked_costs[name]))
            return typed, 'servicebills'

        by_username = {c.upstream_username: c for c in linked if c.upstream_username}
        rows, synced = [], 0  # (expiry day, sub, customer)
        if fresh:
            listed = set()
            for sub in subs[provider.id]:
                listed.add(sub.username)
                rows.append((sub.expiry.date() if sub.expiry else None, sub, by_username.get(sub.username)))
            unlisted = [c for c in linked if c.is_subscription_active and c.upstream_username not in listed]
        else:
            unlisted = [c for c in linked if c.is_subscription_active]
        if not fresh or not read.complete:
            for c in unlisted:
                if (c.upstream_actual_expiry and c.upstream_last_synced_at
                        and c.upstream_last_synced_at > now - READ_FRESH):
                    synced += 1
                    day = c.upstream_actual_expiry.date()
                else:
                    day = appmod._local_day(settings, c.subscription_expiry_date, calendar=True) \
                        if c.subscription_expiry_date else None
                rows.append((day, None, c))

        buckets, people, no_expiry, unlinked = {p: _Bucket() for p in PERIODS}, [], 0, []
        for day, sub, customer in rows:
            if day is None:
                no_expiry += 1
                continue
            if day < today:
                continue
            money, source = cost_of(sub, customer)
            amount = convert(money) if money else None
            buckets['all_active'].add(amount, source)
            if customer is None:
                unlinked.append({'username': sub.username, 'plan': sub.plan_name, 'expires': day.isoformat()})
            if day > tomorrow:
                continue
            when = 'today' if day == today else 'tomorrow'
            buckets[when].add(amount, source)
            buckets['both_days'].add(amount, source)
            plan = plans.get(customer.subscription_plan_id) if customer is not None else None
            people.append({
                'when': when, 'username': sub.username if sub else customer.upstream_username,
                'customer_id': customer.id if customer is not None else None,
                'name': customer.name if customer is not None else None,
                'plan': (sub.plan_name if sub else None) or (plan.name if plan else None),
                'cost': round(amount, 2) if amount is not None else None,
                'cost_from': source if amount is not None else None})
        for p in PERIODS:
            totals[p].merge(buckets[p])
        people.sort(key=lambda x: (x['when'] != 'today', norm(x['name'] or x['username'])))
        users_from = 'upstream' if fresh else (
            'status_sync' if rows and synced == len(rows) else 'servicebills')
        out.append({
            'id': provider.id, 'name': provider.name, 'can_read': can_read(provider),
            'reading': is_running(read, now), 'users_from': users_from,
            'read_at': read.read_at.strftime('%Y-%m-%dT%H:%M:%SZ') if read and read.read_at else None,
            'error': read.last_error if read else None,
            'complete': bool(fresh and read.complete),
            'cost_column': read.cost_column_used if read else None,
            'cost_column_confirmed': bool(read and read.cost_column),
            'not_in_servicebills': len(unlinked),
            'unlinked': sorted(unlinked, key=lambda x: (x['expires'], norm(x['username']))),
            'not_on_upstream': len(unlisted) if fresh and read.complete else 0,
            'no_expiry': no_expiry,
            **{p: buckets[p].to_dict() for p in PERIODS}, 'people': people})
    return {'today': today.isoformat(), 'tomorrow': tomorrow.isoformat(), 'currency': currency,
            'missing_rates': sorted(missing_rates), 'providers': out,
            'totals': {p: totals[p].to_dict() for p in PERIODS}}


# --- Plan links --------------------------------------------------------------

def plan_links_view(appmod, provider):
    """What the "Link plans" window shows for one upstream."""
    tid = provider.tenant_id
    scope = {'tenant_id': tid, 'upstream_provider_id': provider.id}
    read = appmod.UpstreamRead.query.filter_by(**scope).first()
    subscribers = appmod.UpstreamSubscriber.query.filter_by(**scope).all()
    links = {l.subscription_plan_id: l.upstream_plan_name
             for l in appmod.UpstreamPlanLink.query.filter_by(**scope)}
    prices = _plan_prices(read, subscribers)
    plan_of = {s.username: s.plan_name for s in subscribers if s.plan_name}
    names = Counter(s.plan_name for s in subscribers if s.plan_name)
    for name in ((read.prices if read else None) or {}):
        if norm(name) not in {norm(n) for n in names}:
            names[name] = 0
    used = defaultdict(Counter)
    count = Counter()
    for c in appmod.Customer.query.filter_by(tenant_id=tid, upstream_provider_id=provider.id):
        count[c.subscription_plan_id] += 1
        if c.upstream_username in plan_of:
            used[c.subscription_plan_id][plan_of[c.upstream_username]] += 1
    rows = []
    for plan in appmod.SubscriptionPlan.query.filter_by(tenant_id=tid).order_by(
            appmod.SubscriptionPlan.price, appmod.SubscriptionPlan.id):
        if not count[plan.id] and plan.id not in links:
            continue
        linked, seen = links.get(plan.id), used[plan.id]
        top = seen.most_common(1)
        rows.append({
            'plan_id': plan.id, 'name': plan.name, 'price': float(plan.price), 'currency': plan.currency or 'USD',
            'typed_cost': float(plan.cost) if plan.cost else None, 'customers': count[plan.id],
            'link': linked,
            'link_found': linked is None or norm(linked) in {norm(n) for n in names},
            'on_other_plan': sum(n for name, n in seen.items() if norm(name) != norm(linked)) if linked else 0,
            'suggestion': {'name': top[0][0], 'matched': top[0][1], 'of': sum(seen.values())} if top else None})
    return {
        'provider': {'id': provider.id, 'name': provider.name, 'can_read': can_read(provider)},
        'read_at': read.read_at.strftime('%Y-%m-%dT%H:%M:%SZ') if read and read.read_at else None,
        'headers': (read.headers if read else None) or [],
        'plan_column': read.plan_column if read else None, 'cost_column': read.cost_column if read else None,
        'plan_column_used': read.plan_column_used if read else None,
        'cost_column_used': read.cost_column_used if read else None,
        'upstream_plans': [{'name': n, 'users': users, 'cost': prices[norm(n)][0] if norm(n) in prices else None,
                            'currency': prices[norm(n)][1] if norm(n) in prices else None}
                           for n, users in sorted(names.items(), key=lambda x: (-x[1], norm(x[0])))],
        'plans': rows}


def save_plan_links(appmod, provider, data):
    """Save links and picked columns. Returns True when the list must be read
    again (a column changed). Raises ValueError on bad input. Does not commit."""
    if not isinstance(data, dict):
        raise ValueError('Nothing to save.')
    tid, db = provider.tenant_id, appmod.db
    scope = {'tenant_id': tid, 'upstream_provider_id': provider.id}
    plan_ids = {p.id for p in appmod.SubscriptionPlan.query.filter_by(tenant_id=tid)}
    current = {l.subscription_plan_id: l for l in appmod.UpstreamPlanLink.query.filter_by(**scope)}
    items = data.get('links', [])
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ValueError('links must be a list.')
    for item in items:
        plan_id, name = item.get('plan_id'), item.get('upstream_plan_name')
        if plan_id not in plan_ids:
            raise ValueError('That plan does not exist.')
        if name is not None and not isinstance(name, str):
            raise ValueError('The upstream plan must be a name.')
        name = (name or '').strip()
        if len(name) > 200:
            raise ValueError('That upstream plan name is too long.')
        link = current.get(plan_id)
        if not name:
            if link is not None:
                db.session.delete(current.pop(plan_id))
        elif link is not None:
            link.upstream_plan_name = name
        else:
            current[plan_id] = appmod.UpstreamPlanLink(subscription_plan_id=plan_id, upstream_plan_name=name, **scope)
            db.session.add(current[plan_id])
    changed = False
    read = appmod.UpstreamRead.query.filter_by(**scope).first()
    for key in ('plan_column', 'cost_column'):
        if key not in data:
            continue
        value = data[key] or None
        if value is not None and value not in ((read.headers if read else None) or []):
            raise ValueError("That column isn't on the upstream's page.")
        if read is not None and getattr(read, key) != value:
            # Confirming the column already in use needs no new read.
            if value != getattr(read, key + '_used') or value is None:
                changed = True
            setattr(read, key, value)
    return changed
