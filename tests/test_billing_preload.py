"""Regression coverage for the nightly tenant billing pass."""
from datetime import datetime

from dateutil.relativedelta import relativedelta
from sqlalchemy import event

from app import (BalanceLog, Customer, Payment, Reseller, ResellerPayment,
                 db, generate_missing_payments)
from tests.conftest import make_tenant
from tests.test_reseller_billing import _make_plan, _make_reseller


def _customer(tid, name, plan, start, balance=0, reseller_id=None):
    customer = Customer(tenant_id=tid, name=name, phone="111", address="addr",
                        subscription_plan_id=plan, subscription_start_date=start,
                        subscription_expiry_date=start + relativedelta(months=1),
                        is_subscription_active=True, balance=balance, reseller_id=reseller_id)
    db.session.add(customer)
    return customer


def test_mixed_billing_and_credit_settlement(app, client):
    headers = make_tenant(client, "Mixed", "preload1")
    basic = _make_plan(client, headers, price=20)
    premium = _make_plan(client, headers, name="Premium", price=40)
    rid = _make_reseller(client, headers)
    current = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start, first, following = [current + relativedelta(months=i) for i in (-2, -1, 1)]

    with app.app_context():
        reseller = db.session.get(Reseller, rid)
        tid = reseller.tenant_id
        direct = _customer(tid, "Direct", basic, start, 25)
        linked = _customer(tid, "Linked", premium, start, reseller_id=rid)
        owing = _customer(tid, "Owing", basic, current, -25)
        db.session.flush()
        db.session.add_all([
            Payment(tenant_id=tid, customer_id=direct.id, date=current, amount=25,
                    paid=True, pre_payment=True),
            Payment(tenant_id=tid, customer_id=owing.id, date=current, amount=50,
                    paid=False, pre_payment=False),
            ResellerPayment(tenant_id=tid, reseller_id=rid, customer_id=linked.id,
                            amount=40, type="credit_added", date=first),
        ])
        reseller.balance = 40
        db.session.commit()
        before = BalanceLog.query.filter_by(tenant_id=tid).order_by(BalanceLog.id.desc()).first().id

        generate_missing_payments(tid)

        assert [(c.balance, c.subscription_expiry_date) for c in (direct, linked, owing)] == [
            (-15, following), (0, following), (-25, following)]
        assert reseller.balance == 80
        rows = Payment.query.filter_by(tenant_id=tid).order_by(Payment.date, Payment.id)
        assert [(p.date, p.amount, p.paid, p.settled_from_credit) for p in rows
                if p.customer_id == direct.id and not p.pre_payment] == [
            (first, 20, True, True), (current, 5, True, True), (current, 15, False, False)]
        assert [(p.amount, p.paid, p.settled_from_credit) for p in rows if p.customer_id == owing.id] == [
            (25, True, True), (25, False, False)]
        assert not any(p.customer_id == linked.id for p in rows)
        charges = ResellerPayment.query.filter_by(tenant_id=tid).order_by(ResellerPayment.date)
        assert [(p.customer_id, p.date, p.type, p.amount) for p in charges] == [
            (linked.id, first, "credit_added", 40), (linked.id, current, "credit_added", 40)]
        logs = BalanceLog.query.filter_by(tenant_id=tid).filter(BalanceLog.id > before).order_by(BalanceLog.id).all()
        assert len(logs) == 3
        assert [(log.balance_before, log.balance_after, log.reason) for log in logs
                if log.customer_id == direct.id] == [
            (25, 5, f"Subscription bill ({first:%Y-%m-%d})"),
            (5, -15, f"Subscription bill ({current:%Y-%m-%d})")]
        assert [(log.balance_before, log.balance_after, log.reason) for log in logs
                if log.reseller_id == rid] == [(40, 80, "Credit added: Billing cycle charge for customer Linked")]


def test_billing_selects_constant_when_no_cycles_due(app, client):
    headers = make_tenant(client, "Scale", "preload2")
    plan = _make_plan(client, headers)
    rid = _make_reseller(client, headers)
    with app.app_context():
        tid = db.session.get(Reseller, rid).tenant_id
        now = datetime.utcnow()

        def count_selects():
            selects = []

            def record(conn, cursor, statement, params, context, executemany):
                if statement.lstrip().upper().startswith("SELECT"):
                    selects.append(statement)

            event.listen(db.engine, "before_cursor_execute", record)
            try:
                generate_missing_payments(tid)
            finally:
                event.remove(db.engine, "before_cursor_execute", record)
            return len(selects)

        _customer(tid, "First", plan, now)
        db.session.commit()
        baseline = count_selects()
        for i in range(50):
            _customer(tid, f"Extra{i}", plan, now, reseller_id=rid if i % 2 else None)
        db.session.commit()
        assert 8 <= baseline == count_selects() <= 10
