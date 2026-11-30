"""Collector privacy, office filtering, and tenant boundaries for payments."""
from datetime import datetime

import pytest
import app as appmod
from tests.conftest import make_tenant
from tests.test_payment_totals import _setup, _login


@pytest.fixture
def scope(client):
    admin = _setup(client, 'scope')
    tid = appmod.User.query.filter_by(username='scope_admin').one().tenant_id
    users = {}
    headers = {'admin': admin}
    for name, role in [('a', 'collector'), ('b', 'collector'), ('cash', 'cashier'),
                       ('mixed', 'admin,collector'), ('finance', 'finance'),
                       ('multi', ' employee, Collector '), ('fake', 'collector_helper')]:
        user = appmod.User(tenant_id=tid, username='scope_' + name, role=role)
        user.set_password('pw')
        appmod.db.session.add(user)
        appmod.db.session.flush()
        users[name] = user.id
    cid = appmod.Customer.query.filter_by(tenant_id=tid).one().id
    appmod.Payment.query.filter_by(tenant_id=tid).delete()
    rows = {}
    for name, amount, owner, collected, paid, refund, day in [
        ('open', 10, None, False, False, False, 1),
        ('own_old', 20, 'a', True, False, False, 2),
        ('own_new', 30, 'a', True, False, False, 20),
        ('other', 40, 'b', True, False, False, 3),
        ('paid', 50, 'a', True, True, False, 4),
        ('refund', 60, 'a', True, False, True, 5),
        ('open_refund', 70, None, False, False, True, 6),
        ('direct_paid', 80, None, False, True, False, 7),
        ('reverted', 90, 'b', False, False, False, 8),
    ]:
        row = appmod.Payment(tenant_id=tid, customer_id=cid, amount=amount,
            currency='USD', fx_rate_to_reporting=1, paid=paid, collected=collected,
            is_refund=refund, collected_by_id=users.get(owner),
            collected_amount=amount - 1 if collected else None,
            date=datetime(2026, 1, day), collected_at=datetime(2026, 1, day) if collected else None)
        appmod.db.session.add(row)
        appmod.db.session.flush()
        rows[name] = row.id
    appmod.db.session.commit()
    for name in users:
        headers[name] = _login(client, 'scope_' + name)
    return headers, users, rows, cid


def _get(client, headers, **params):
    response = client.get('/api/payments', headers=headers, query_string=params)
    assert response.status_code == 200, response.get_data(as_text=True)
    body = response.get_json()
    rows = body['payments']
    totals = body['totals']
    for bucket, selected, amount in [
        ('collected', [p for p in rows if p['collected'] and not p['is_refund']],
         lambda p: p['collected_amount'] if p['collected_amount'] is not None else p['amount']),
        ('uncollected', [p for p in rows if not p['collected'] and not p['paid'] and not p['is_refund']], lambda p: p['amount']),
        ('unpaid', [p for p in rows if not p['paid'] and not p['is_refund']], lambda p: p['amount']),
        ('paid', [p for p in rows if p['paid'] and not p['is_refund'] and not p['is_gratis']], lambda p: p['amount']),
    ]:
        assert totals[bucket]['count'] == len(selected)
        assert totals[bucket]['amount'] == sum(amount(p) for p in selected)
    return {p['id'] for p in rows}


@pytest.mark.parametrize('params', [
    {}, {'collected_by': 'all'}, {'collected_by': 'other'}, {'status': 'paid'},
    {'collected_date': 'invalid'}, {'start_date': 'invalid', 'end_date': 'invalid',
     'paid_date_start': 'invalid', 'paid_date_end': 'invalid'},
])
def test_collector_scope_and_tampering(client, scope, params):
    headers, users, rows, cid = scope
    expected = {rows[k] for k in ('open', 'own_old', 'own_new', 'reverted')}
    assert _get(client, headers['a'], **params) == expected
    assert _get(client, headers['a'], collected_by=str(users['b']), status='paid',
                collected_date='2026-12-01', start_date='2026-12-01', end_date='2026-12-01',
                paid_date_start='2026-12-01', paid_date_end='2026-12-01') == expected
    assert _get(client, headers['a'], search_query='missing') == set()
    assert _get(client, headers['a'], customer_id=cid, search_query='Cust') == expected
    assert _get(client, headers['a'], customer_id=999999) == set()
    assert _get(client, headers['multi']) == {rows[k] for k in ('open', 'reverted')}
    assert _get(client, headers['b']) == {rows[k] for k in ('open', 'other', 'reverted')}
    page = client.get('/api/payments', headers=headers['a'], query_string={'per_page': 1}).get_json()
    assert len(page['payments']) == 1
    assert page['total'] == 4
    assert page['totals']['collected']['awaiting_amount'] == 48
    assert page['totals']['unpaid']['amount'] == 150


def test_office_collector_filters(client, scope):
    headers, users, rows, _ = scope
    for role in ('admin', 'finance', 'cash', 'mixed'):
        assert _get(client, headers[role], collected_by='') == set(rows.values())
        assert _get(client, headers[role], collected_by='invalid') == set(rows.values())
        assert _get(client, headers[role], collected_by='all') == {rows[k] for k in ('own_old', 'own_new', 'other')}
        assert _get(client, headers[role], collected_by=users['a']) == {rows[k] for k in ('own_old', 'own_new')}
        assert _get(client, headers[role], collected_by=users['b']) == {rows['other']}


def test_collectors_endpoint_and_tenant_isolation(client, scope):
    headers, users, rows, _ = scope
    other = _setup(client, 'foreign')
    tid = appmod.User.query.filter_by(username='foreign_admin').one().tenant_id
    outsider = appmod.User(tenant_id=tid, username='foreign_collector', role='collector')
    outsider.set_password('pw')
    appmod.db.session.add(outsider)
    appmod.db.session.commit()
    expected = {users[k] for k in ('a', 'b', 'cash', 'mixed', 'multi')}
    for role in ('admin', 'finance', 'cash', 'mixed'):
        response = client.get('/api/payments/collectors', headers=headers[role])
        assert response.status_code == 200
        data = response.get_json()
        assert {u['id'] for u in data} == expected
        assert all(u['full_name'] == u['username'] for u in data)
    assert client.get('/api/payments/collectors', headers=headers['a']).status_code == 403
    assert client.get('/api/payments/collectors').status_code == 401
    assert _get(client, headers['a']) == {rows[k] for k in ('open', 'own_old', 'own_new', 'reverted')}
    assert _get(client, headers['admin']) == set(rows.values())
    assert _get(client, headers['admin'], collected_by=outsider.id) == set()
    assert _get(client, other).isdisjoint(rows.values())
