"""Equivalence and query bounds for the projected ONU display/matcher paths."""
import difflib
import random
from types import SimpleNamespace

import app as appmod
from tests.conftest import make_tenant
from tests.test_onu_label_matcher import add_customer, onu, setup_devices


def legacy_proposals(onus, customers):
    onus = [o for o in onus if isinstance(o, dict) and appmod._normalize_mac(o.get('mac_address'))]
    candidates = []
    for row in onus:
        key = appmod._normalize_label(row.get('description'))
        if not key:
            continue
        for customer in customers:
            other = appmod._normalize_label(customer.name)
            if not other:
                continue
            if key == other:
                ratio = 1.0
            else:
                if min(len(key), len(other)) < appmod._LABEL_FUZZY_MIN_LENGTH:
                    continue
                ratio = difflib.SequenceMatcher(None, key, other).ratio()
                if ratio < appmod._LABEL_MATCH_THRESHOLD:
                    continue
            candidates.append((ratio, row, customer))
    candidates.sort(key=lambda r: (-r[0], r[1]['mac_address'], r[2].id))
    macs, ids, proposals = set(), set(), []
    for ratio, row, customer in candidates:
        if row['mac_address'] in macs or customer.id in ids:
            continue
        macs.add(row['mac_address'])
        ids.add(customer.id)
        proposals.append({'onu': row, 'customer': {'id': customer.id, 'name': customer.name},
                          'confidence': round(ratio, 3)})
    return (proposals, [o for o in onus if o['mac_address'] not in macs],
            [{'id': c.id, 'name': c.name} for c in customers if c.id not in ids])


def test_randomized_proposals_equal_original():
    rng = random.Random(416)
    for _ in range(60):
        names = ['', None, 'Ali', 'Alia', 'Taleb Caffe', 'Taleb Caffee',
                 'a' * 210 + 'bc', 'a' * 210 + 'cb']
        names += [''.join(rng.choices('abcdef ', k=rng.randrange(3, 24))) for _ in range(35)]
        customers = [SimpleNamespace(id=i, name=n) for i, n in enumerate(names)]
        rows = []
        for i in range(35):
            name = rng.choice(names) or ''
            label = rng.choice([name, name.upper(), name + 'a', name[:-1], '---'])
            rows.append(onu(f'aa:00:00:00:00:{i % 30:02x}', label))
        rows += [None, {'mac_address': 123}, onu('bb:00:00:00:00:01', 123)]
        rng.shuffle(customers)
        rng.shuffle(rows)
        assert appmod._propose_label_matches(rows, customers) == legacy_proposals(rows, customers)


def test_customer_projection_once_for_multiple_olts(app, client, monkeypatch):
    from sqlalchemy import event

    hdr = make_tenant(client, 'Projected ONU', 'projected_onu_admin')
    device = setup_devices(client, hdr)
    cid = add_customer(app, 'Projected ONU', 'Bridge', 'AA-BB-CC-DD-EE-FF')
    # A different tenant's matching MAC must never enter the projection.
    make_tenant(client, 'Other ONU', 'other_onu_admin')
    add_customer(app, 'Other ONU', 'Hidden', 'aa:bb:cc:dd:ee:ff')
    with app.app_context():
        source = appmod.NetworkDevice.query.get(device['id'])
        devices = [source]
        for i in range(2):
            row = appmod.NetworkDevice(tenant_id=source.tenant_id, name=f'OLT {i}',
                                       device_type='vsol_olt', host=f'10.0.0.{i + 2}',
                                       username='admin', password='public')
            appmod.db.session.add(row)
            devices.append(row)
        appmod.db.session.flush()
        device_ids = [d.id for d in devices]
        for d in devices:
            appmod.db.session.add(appmod.NetworkAgentJob(
                tenant_id=source.tenant_id, device_id=d.id, operation='olt_status',
                status='done', result=[onu('aa:bb:cc:dd:ee:ff', 'Bridge')]))
        appmod.db.session.commit()

    statements = []
    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith('SELECT') and 'customer.' in statement.lower():
            statements.append(statement)

    with app.app_context():
        event.listen(appmod.db.engine, 'before_cursor_execute', capture)
        try:
            # Use the authenticated endpoint so tenant context is real.
            body = client.get('/api/network-tree', headers=hdr)
            assert body.status_code == 200
            assert len(statements) == 1
            assert 'customer.phone' not in statements[0].lower()
            statements.clear()
            poll_id = appmod.NetworkAgentJob.query.filter_by(device_id=device_ids[0]).first().id
            poll = client.get(f'/api/network-jobs/{poll_id}', headers=hdr).get_json()
            customers = poll['result'][0]['customers']
            assert [c['id'] for c in customers] == [cid]
            assert customers[0]['onu_mac_address'] == 'AA-BB-CC-DD-EE-FF'
            assert len(statements) == 1
        finally:
            event.remove(appmod.db.engine, 'before_cursor_execute', capture)

    urls = ['/api/network-tree', f'/api/network-jobs/{poll_id}',
            f'/api/network-map?olt_device_id={device_ids[0]}',
            f'/api/network-map/unplaced-onus?olt_device_id={device_ids[0]}']
    projected = [client.get(url, headers=hdr).get_json() for url in urls]

    def legacy_resolve(rows, customer_map=None):
        if not isinstance(rows, list):
            return rows
        wanted = {appmod._normalize_mac(o.get('mac_address'))
                  for o in rows if isinstance(o, dict)}
        matches = {}
        if wanted:
            for c in appmod.tenant_query(appmod.Customer).filter(
                    appmod.Customer.onu_mac_address.isnot(None)).all():
                key = appmod._normalize_mac(c.onu_mac_address)
                if key in wanted:
                    matches.setdefault(key, []).append({
                        'id': c.id, 'name': c.name,
                        'is_subscription_active': bool(c.is_subscription_active),
                        'onu_mac_address': c.onu_mac_address,
                        'onu_last_seen_at': c.onu_last_seen_at.strftime('%Y-%m-%d %H:%M:%S')
                            if c.onu_last_seen_at else None})
        return [{**o, 'customers': matches.get(appmod._normalize_mac(o.get('mac_address')), [])}
                if isinstance(o, dict) else o for o in rows]

    monkeypatch.setattr(appmod, '_resolve_onu_customers', legacy_resolve)
    assert projected == [client.get(url, headers=hdr).get_json() for url in urls]
