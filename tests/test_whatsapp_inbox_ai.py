from time import perf_counter
from types import SimpleNamespace
from unittest.mock import MagicMock

import gevent
import pytest
from gevent.event import Event
from gevent.pool import Pool
from sqlalchemy import URL, create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import QueuePool

import app as appmod
import cs_agent_tools
import whatsapp_inbox as wi
from tests.conftest import make_tenant
from tests.inbox_helpers import FakeResponse, seed_customer


def _tenant(app, client, name, user):
    hdr = make_tenant(client, name, user)
    with app.app_context():
        return hdr, appmod.User.query.filter_by(username=user).first().tenant_id


def _settings():
    s = MagicMock()
    s.access_token = "tok"; s.phone_number_id = "PN"; s.api_version = "v19.0"
    return s


def test_failed_gemini_flush_still_sends_rule_reply(app, client, monkeypatch):
    headers, tenant_id = _tenant(app, client, "Biz Retry", "retry_admin")
    seed_customer(client, headers, "70777888")
    session = appmod.db.session
    session.add(appmod.CSAgentSettings(tenant_id=tenant_id, gemini_api_key="fake"))
    session.commit()
    customer = appmod.Customer.query.filter_by(tenant_id=tenant_id).one()
    failures = []

    def failed_gemini(*args, **kwargs):
        # Duplicate tenant settings leave the session requiring rollback.
        session.add(appmod.CSAgentSettings(tenant_id=tenant_id))
        with pytest.raises(IntegrityError):
            session.flush()
        failures.append(not session().is_active)
        return None

    fallback = {"intent": "balance", "reply_text": "Your balance is zero."}
    send = MagicMock(return_value=FakeResponse(body={"messages": [{"id": "wamid.retry"}]}))
    monkeypatch.setattr(cs_agent_tools, "query_gemini_agent", failed_gemini)
    monkeypatch.setattr(cs_agent_tools, "process_customer_message_ai", MagicMock(return_value=fallback))
    monkeypatch.setattr(cs_agent_tools.requests, "post", send)

    result = cs_agent_tools.handle_whatsapp_cs_ai_reply(
        appmod, tenant_id, "96170777888", customer, "balance", settings=_settings())

    assert failures == [True]
    assert result["ai_source"] == "rules"
    assert result["reply_text"] == fallback["reply_text"]
    send.assert_called_once()
    assert send.call_args.kwargs["json"]["text"]["body"] == fallback["reply_text"]


def test_customer_request_stays_responsive_during_ten_slow_ai_replies(
        app, client, monkeypatch, tmp_path):
    headers, tenant_id = _tenant(app, client, "Biz Burst", "burst_admin")
    seed_customer(client, headers, "70777888")
    db = appmod.db
    db.session.add(appmod.CSAgentSettings(tenant_id=tenant_id, gemini_api_key="fake"))
    db.session.commit()
    db.session.remove()

    # Use the old six-connection limit to catch replies that hold a checkout.
    engine = create_engine(URL.create("sqlite", database=str(tmp_path / "burst.db")),
                           poolclass=QueuePool, pool_size=6, max_overflow=0, pool_timeout=0.1)
    ready = Event()
    transactions = []
    sends = []

    def slow_gemini(*args, **kwargs):
        transactions.append(db.session().in_transaction())
        if len(transactions) == 10:
            ready.set()
        gevent.sleep(3)
        return {"intent": "gemini_agent", "reply_text": "Your service is active."}

    def send_text(url, *, json, headers, timeout):
        sends.append(db.session().in_transaction())
        return FakeResponse(body={"messages": [{"id": f"wamid.{json['to']}"}]})

    def reply(index):
        with app.app_context():
            customer = appmod.Customer.query.filter_by(tenant_id=tenant_id).one()
            return cs_agent_tools.handle_whatsapp_cs_ai_reply(
                appmod, tenant_id, f"961707778{index:02}", customer, "hello",
                settings=SimpleNamespace(access_token="tok", phone_number_id="PN"))

    monkeypatch.setattr(cs_agent_tools, "query_gemini_agent", slow_gemini)
    monkeypatch.setattr(cs_agent_tools.requests, "post", send_text)
    try:
        with db.engine.connect() as source, engine.connect() as target:
            source.connection.driver_connection.backup(target.connection.driver_connection)
        with monkeypatch.context() as patch:
            patch.setitem(db.engines, None, engine)
            jobs = [gevent.spawn(reply, index) for index in range(10)]
            try:
                assert ready.wait(timeout=2)
                assert transactions == [False] * 10
                assert engine.pool.checkedout() == 0
                started = perf_counter()
                response = client.get("/api/customers", headers=headers)
                assert perf_counter() - started < 1
                assert response.status_code == 200
                assert all(not job.ready() for job in jobs)
                gevent.joinall(jobs, timeout=5, raise_error=True)
                assert all(job.ready() and job.value["ai_source"] == "gemini" for job in jobs)
                assert sends == [False] * 10
            finally:
                gevent.killall(jobs)
                db.session.remove()
    finally:
        engine.dispose()


def test_run_background_queues_work_for_a_full_pool(app, monkeypatch):
    monkeypatch.setattr(wi, "SYNC_BACKGROUND_TASKS", False)
    pool = Pool(1)
    release = Event()
    finished = Event()
    calls = []
    occupying = pool.spawn(release.wait)

    def second():
        calls.append("second")
        finished.set()

    try:
        wi.run_background(app, lambda: calls.append("first"), pool)
        wi.run_background(app, second, pool)
        gevent.sleep(0)
        assert calls == []
        release.set()
        assert finished.wait(timeout=2)
        assert calls == ["first", "second"]
    finally:
        release.set()
        occupying.join(timeout=2)
        pool.join(timeout=2)


def test_ai_reply_is_recorded_as_ai_message(app, client, monkeypatch):
    hdr, tid = _tenant(app, client, "Biz AI", "ai_admin")
    seed_customer(client, hdr, "70777888", name="Salim")
    monkeypatch.setattr(cs_agent_tools.requests, "post", lambda *a, **kw: FakeResponse(body={"messages": [{"id": "wamid.AI1"}]}))
    with app.app_context():
        cust = appmod.Customer.query.filter_by(tenant_id=tid).first()
        wi.upsert_conversation(appmod, tid, "96170777888"); appmod.db.session.commit()
        res = cs_agent_tools.handle_whatsapp_cs_ai_reply(appmod, tid, "96170777888", cust, "رصيدي", settings=_settings())
        assert res["ai_source"] == "rules" and res["gemini_configured"] is False and res["inbox_send_failed"] is False
        ai = appmod.WhatsAppMessage.query.filter_by(sender="ai").all()
        assert len(ai) == 1 and ai[0].wa_message_id == "wamid.AI1" and ai[0].text == res["reply_text"]


def test_ai_text_send_failure_flags_send_failed(app, client, monkeypatch):
    hdr, tid = _tenant(app, client, "Biz AIF", "aif_admin")
    seed_customer(client, hdr, "70777889")
    monkeypatch.setattr(cs_agent_tools.requests, "post",
                        lambda *a, **kw: FakeResponse(ok=False, status_code=400, body={"error": {"code": 131047, "message": "Re-engagement"}}))
    with app.app_context():
        cust = appmod.Customer.query.filter_by(tenant_id=tid).first()
        res = cs_agent_tools.handle_whatsapp_cs_ai_reply(appmod, tid, "96170777889", cust, "hi", settings=_settings())
        assert res["inbox_send_failed"] is True
        conv = wi.find_conversation_by_phone(appmod, tid, "96170777889")
        assert conv.attention_reason == "send_failed"
        failed = appmod.WhatsAppMessage.query.filter_by(sender="ai").first()
        assert failed.status == "failed" and failed.error_code == "131047"


def test_after_ai_reply_flags(app, client, monkeypatch):
    _, tid = _tenant(app, client, "Biz After", "after_admin")
    pushes = []
    monkeypatch.setattr(appmod, "send_push_notification", lambda p, **kw: pushes.append(p) or 1)
    with app.app_context():
        conv = wi.upsert_conversation(appmod, tid, "96170100200"); appmod.db.session.commit()
        wi.after_ai_reply(appmod, tid, "96170100200", {"reply_text": "x", "ai_source": "gemini", "gemini_configured": True})
        assert conv.needs_attention is False
        wi.after_ai_reply(appmod, tid, "96170100200", {"reply_text": "x", "ai_source": "rules", "gemini_configured": False})
        assert conv.needs_attention is False  # tenant without Gemini relies on rules by design
        wi.after_ai_reply(appmod, tid, "96170100200", {"reply_text": "x", "ai_source": "rules", "gemini_configured": True})
        assert conv.attention_reason == "ai_failed"
        wi.clear_attention(conv); appmod.db.session.commit()
        wi.after_ai_reply(appmod, tid, "96170100200", None)
        assert conv.attention_reason == "ai_failed"
        wi.clear_attention(conv); appmod.db.session.commit()
        wi.after_ai_reply(appmod, tid, "96170100200", {"reply_text": "x", "ai_source": "rules", "gemini_configured": False, "escalate": True})
        assert conv.attention_reason == "escalated"
    assert len(pushes) >= 1


def test_escalate_to_human_flags_existing_conversation(app, client, monkeypatch):
    hdr, tid = _tenant(app, client, "Biz Esc", "esc_admin")
    seed_customer(client, hdr, "70555666")
    monkeypatch.setattr(appmod, "send_push_notification", lambda p, **kw: 1)
    with app.app_context():
        conv = wi.upsert_conversation(appmod, tid, "96170555666"); appmod.db.session.commit()
        cust = appmod.Customer.query.filter_by(tenant_id=tid).first()
        cs_agent_tools.escalate_to_human(appmod, tid, cust.id, "need human", "summary", phone="96170555666")
        assert conv.attention_reason == "escalated"
        # No conversation for this phone -> nothing created.
        cs_agent_tools.escalate_to_human(appmod, tid, None, "r", "s", phone="96171999999")
        assert wi.find_conversation_by_phone(appmod, tid, "96171999999") is None
