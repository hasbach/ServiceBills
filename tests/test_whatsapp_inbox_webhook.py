# tests/test_whatsapp_inbox_webhook.py
import pytest

import app as appmod
import cs_agent_tools
import storage
import whatsapp_inbox as wi
from tests.inbox_helpers import signed_post, seed_customer, setup_wa_tenant, wa_payload, FakeResponse


@pytest.fixture
def env(app, client, monkeypatch, tmp_path):
    monkeypatch.setattr(wi, "SYNC_BACKGROUND_TASKS", True)
    monkeypatch.setattr(storage, "UPLOAD_ROOT", str(tmp_path))
    monkeypatch.setattr(storage, "_backend", storage.LocalBackend())
    pushes, ai_calls = [], []
    monkeypatch.setattr(appmod, "send_push_notification", lambda payload, **kw: pushes.append(payload) or 1)
    monkeypatch.setattr(cs_agent_tools, "handle_whatsapp_cs_ai_reply",
                        lambda **kw: ai_calls.append(kw) or {"reply_text": "ok", "ai_source": "gemini", "gemini_configured": True})
    monkeypatch.setattr(cs_agent_tools, "handle_whatsapp_audio_transcription", lambda *a, **kw: "وين الانترنت")
    monkeypatch.setattr(cs_agent_tools, "download_meta_media", lambda *a, **kw: (b"\x89PNGfake", "image/png"))
    monkeypatch.setattr(appmod.requests, "post", lambda *a, **kw: FakeResponse())
    hdr, tid = setup_wa_tenant(app, client, "Biz WH", "wh_admin", "PNID_WH")
    return {"hdr": hdr, "tid": tid, "pushes": pushes, "ai_calls": ai_calls}


def _send(client, *messages, statuses=None):
    return signed_post(client, wa_payload("PNID_WH", messages=list(messages), statuses=statuses), "s3cret")


def _conv(app, tid):
    return appmod.WhatsAppConversation.query.filter_by(tenant_id=tid).first()


def test_text_from_known_customer_is_stored_and_ai_runs(app, client, env):
    seed_customer(client, env["hdr"], "70123456", name="Rami")
    r = _send(client, {"from": "96170123456", "id": "wamid.T1", "type": "text", "text": {"body": "hello"}})
    assert r.status_code == 200
    with app.app_context():
        conv = _conv(app, env["tid"])
        assert conv.customer_id is not None and conv.contact_name == "Cust"
        msgs = appmod.WhatsAppMessage.query.filter_by(conversation_id=conv.id).all()
        assert [(m.direction, m.msg_type, m.text) for m in msgs] == [("in", "text", "hello")]
        assert conv.needs_attention is False
    assert len(env["ai_calls"]) == 1 and env["pushes"] == []


def test_duplicate_delivery_is_ignored_entirely(app, client, env):
    seed_customer(client, env["hdr"], "70123456")
    m = {"from": "96170123456", "id": "wamid.DUP", "type": "text", "text": {"body": "hello"}}
    _send(client, m)
    _send(client, m)
    with app.app_context():
        assert appmod.WhatsAppMessage.query.filter_by(wa_message_id="wamid.DUP").count() == 1
    assert len(env["ai_calls"]) == 1


def test_unknown_sender_flagged_and_pushed(app, client, env):
    _send(client, {"from": "96179000000", "id": "wamid.U1", "type": "text", "text": {"body": "hi"}})
    with app.app_context():
        conv = _conv(app, env["tid"])
        assert conv.needs_attention and conv.attention_reason == "unknown_sender"
    assert len(env["pushes"]) == 1 and env["pushes"][0]["body"].startswith("Unknown sender")


def test_image_flags_media_and_is_downloaded(app, client, env):
    seed_customer(client, env["hdr"], "70123456")
    _send(client, {"from": "96170123456", "id": "wamid.I1", "type": "image", "image": {"id": "MEDIA_I", "caption": "receipt"}})
    with app.app_context():
        conv = _conv(app, env["tid"])
        assert conv.attention_reason == "media_received"
        msg = appmod.WhatsAppMessage.query.filter_by(wa_message_id="wamid.I1").first()
        assert msg.media_status == "stored" and storage.read_bytes(msg.media_key) == b"\x89PNGfake"


def test_sticker_is_not_flagged(app, client, env):
    seed_customer(client, env["hdr"], "70123456")
    _send(client, {"from": "96170123456", "id": "wamid.S1", "type": "sticker", "sticker": {"id": "MEDIA_S"}})
    with app.app_context():
        assert _conv(app, env["tid"]).needs_attention is False


def test_voice_note_transcript_saved(app, client, env):
    seed_customer(client, env["hdr"], "70123456")
    _send(client, {"from": "96170123456", "id": "wamid.V1", "type": "audio", "audio": {"id": "MEDIA_V"}})
    with app.app_context():
        msg = appmod.WhatsAppMessage.query.filter_by(wa_message_id="wamid.V1").first()
        assert msg.msg_type == "audio" and msg.transcript == "وين الانترنت"
    assert env["ai_calls"][0]["is_voice"] is True


def test_paused_conversation_skips_ai_and_flags_awaiting_admin(app, client, env):
    seed_customer(client, env["hdr"], "70123456")
    with app.app_context():
        conv = wi.upsert_conversation(appmod, env["tid"], "96170123456")
        conv.ai_paused = True
        from datetime import datetime
        conv.last_admin_reply_at = datetime.utcnow()
        appmod.db.session.commit()
    _send(client, {"from": "96170123456", "id": "wamid.P1", "type": "text", "text": {"body": "still down"}})
    with app.app_context():
        assert _conv(app, env["tid"]).attention_reason == "awaiting_admin"
    assert env["ai_calls"] == [] and len(env["pushes"]) == 1


def test_ai_inactive_flags_and_keeps_ticket(app, client, env):
    seed_customer(client, env["hdr"], "70123456")
    with app.app_context():
        appmod.db.session.add(appmod.CSAgentSettings(tenant_id=env["tid"], is_active=False))
        appmod.db.session.commit()
    _send(client, {"from": "96170123456", "id": "wamid.X1", "type": "text", "text": {"body": "hi"}})
    with app.app_context():
        assert _conv(app, env["tid"]).attention_reason == "ai_inactive"
        assert appmod.SupportTicket.query.filter_by(tenant_id=env["tid"]).count() == 1
        system_msgs = appmod.WhatsAppMessage.query.filter_by(sender="system").all()
        assert len(system_msgs) == 1 and system_msgs[0].wa_message_id == "wamid.OUT1"
    assert env["ai_calls"] == []


def test_forwarding_mobile_messages_not_persisted(app, client, env):
    with app.app_context():
        s = appmod.WhatsAppSettings.query.filter_by(tenant_id=env["tid"]).first()
        s.forwarding_mobile = "96176000000"
        appmod.db.session.commit()
    _send(client, {"from": "96176000000", "id": "wamid.F1", "type": "text", "text": {"body": "ok"}})
    with app.app_context():
        assert appmod.WhatsAppConversation.query.count() == 0


def test_status_callbacks_update_outbound(app, client, env):
    with app.app_context():
        conv = wi.upsert_conversation(appmod, env["tid"], "96170123456")
        wi.record_outbound(appmod, conv, sender="admin", msg_type="text", text="hi", wa_message_id="wamid.O9")
        appmod.db.session.commit()
    _send(client, statuses=[{"id": "wamid.O9", "status": "delivered", "recipient_id": "96170123456"}])
    with app.app_context():
        assert appmod.WhatsAppMessage.query.filter_by(wa_message_id="wamid.O9").first().status == "delivered"
    _send(client, statuses=[{"id": "wamid.O9", "status": "failed", "errors": [{"code": 131026, "title": "Undeliverable"}]}])
    with app.app_context():
        assert _conv(app, env["tid"]).attention_reason == "send_failed"
    assert len(env["pushes"]) == 1


def test_ai_background_task_reloads_settings_and_customer_in_its_own_session(app, client, env, monkeypatch):
    """Production runs the AI in a greenlet with a fresh app context (so a fresh
    session) after the request's session is gone. ORM objects captured from the
    request are expired by its commits and detached by its teardown, so the AI
    task must re-load them by id. SYNC_BACKGROUND_TASKS hides this, so schedule
    the task ourselves and run it only after the request session is removed."""
    seed_customer(client, env["hdr"], "70123456", name="Rami")
    monkeypatch.setattr(wi, "SYNC_BACKGROUND_TASKS", False)
    scheduled = []
    monkeypatch.setattr(wi, "run_background", lambda flask_app, fn, pool=None: scheduled.append(fn))
    seen = []

    def fake_ai(**kw):
        s, c = kw["settings"], kw["customer"]
        seen.append((s.access_token, s.phone_number_id, c.name if c is not None else None))
        return {"reply_text": "ok", "ai_source": "gemini", "gemini_configured": True}

    monkeypatch.setattr(cs_agent_tools, "handle_whatsapp_cs_ai_reply", fake_ai)
    r = _send(client, {"from": "96170123456", "id": "wamid.BG1", "type": "text", "text": {"body": "hello"}})
    assert r.status_code == 200 and len(scheduled) == 1
    # In tests the request reuses the fixture's app context, so its session is
    # this one; removing it is what request teardown does in production.
    appmod.db.session.remove()
    with app.app_context():
        scheduled[0]()
    assert seen == [("tok", "PNID_WH", "Rami")]
    with app.app_context():
        assert _conv(app, env["tid"]).attention_reason != "ai_failed"


def test_concurrent_duplicate_delivery_skips_ai(app, client, env, monkeypatch):
    """Two simultaneous deliveries of one wamid both pass is_duplicate; the loser
    hits the unique constraint on persist and must be skipped, not re-run the AI."""
    seed_customer(client, env["hdr"], "70123456")
    with app.app_context():
        conv = wi.upsert_conversation(appmod, env["tid"], "96170123456")
        wi.record_inbound(appmod, env["tid"], conv, wi.parse_inbound(
            {"from": "96170123456", "id": "wamid.RACE", "type": "text", "text": {"body": "hello"}}))
        appmod.db.session.commit()
    real_is_duplicate = wi.is_duplicate
    calls = []

    def racy_is_duplicate(*a, **kw):
        calls.append(1)
        return False if len(calls) == 1 else real_is_duplicate(*a, **kw)

    monkeypatch.setattr(wi, "is_duplicate", racy_is_duplicate)
    r = _send(client, {"from": "96170123456", "id": "wamid.RACE", "type": "text", "text": {"body": "hello"}})
    assert r.status_code == 200
    assert env["ai_calls"] == []
    with app.app_context():
        assert appmod.WhatsAppMessage.query.filter_by(wa_message_id="wamid.RACE").count() == 1


def test_is_duplicate_failure_does_not_abort_message(app, client, env, monkeypatch):
    seed_customer(client, env["hdr"], "70123456")

    def boom(*a, **kw):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(wi, "is_duplicate", boom)
    r = _send(client, {"from": "96170123456", "id": "wamid.ID1", "type": "text", "text": {"body": "hello"}})
    assert r.status_code == 200
    with app.app_context():
        assert appmod.WhatsAppMessage.query.filter_by(wa_message_id="wamid.ID1").count() == 1
    assert len(env["ai_calls"]) == 1


def test_ai_crash_mid_flush_rolls_back_before_after_ai_reply(app, client, env, monkeypatch):
    """If handle_whatsapp_cs_ai_reply blows up after leaving a bad pending write
    on the session (e.g. crashes mid-flush), the webhook closure's except branch
    must roll back before calling after_ai_reply -- otherwise the session is left
    in SQLAlchemy's PendingRollback state and the very query that flags
    ai_failed raises instead of running, silently losing the flag."""
    seed_customer(client, env["hdr"], "70123456", name="Rami")
    monkeypatch.setattr(wi, "SYNC_BACKGROUND_TASKS", False)
    scheduled = []
    monkeypatch.setattr(wi, "run_background", lambda flask_app, fn, pool=None: scheduled.append(fn))

    def fake_ai_crashes_mid_flush(**kw):
        # Simulate a real failed-flush state: an invalid row (missing NOT NULL
        # columns) is added and flushed, raising IntegrityError. That leaves
        # the session unusable until it is rolled back.
        conv = wi.find_conversation_by_phone(appmod, kw["tenant_id"], kw["sender_phone"])
        bad = appmod.WhatsAppMessage(tenant_id=kw["tenant_id"], conversation_id=conv.id)
        appmod.db.session.add(bad)
        appmod.db.session.flush()  # raises IntegrityError (direction/sender/msg_type NOT NULL)

    monkeypatch.setattr(cs_agent_tools, "handle_whatsapp_cs_ai_reply", fake_ai_crashes_mid_flush)
    r = _send(client, {"from": "96170123456", "id": "wamid.CRASH1", "type": "text", "text": {"body": "hello"}})
    assert r.status_code == 200 and len(scheduled) == 1
    appmod.db.session.remove()
    with app.app_context():
        scheduled[0]()  # must not raise PendingRollbackError
    with app.app_context():
        assert _conv(app, env["tid"]).attention_reason == "ai_failed"


@pytest.mark.parametrize("transcript", ["voice transcript", None])
def test_voice_ai_transcription_text_and_fallback(app, client, env, monkeypatch, transcript):
    monkeypatch.setattr(cs_agent_tools, "handle_whatsapp_audio_transcription",
                        lambda *a, **kw: transcript)
    _send(client, {"from": "96170123456", "id": "wamid.VF", "type": "audio",
                   "audio": {"id": "MEDIA_VF"}})
    with app.app_context():
        msg = appmod.WhatsAppMessage.query.filter_by(wa_message_id="wamid.VF").one()
        assert msg.transcript == transcript
        expected = f"[رسالة صوتية]: {transcript}" if transcript else "[AUDIO message received]"
    assert env["ai_calls"][0]["incoming_text"] == expected


def test_voice_ticket_keeps_transcript(app, client, env, monkeypatch):
    seed_customer(client, env["hdr"], "70123456")
    with app.app_context():
        appmod.db.session.add(appmod.CSAgentSettings(tenant_id=env["tid"], is_active=False))
        appmod.db.session.commit()
    monkeypatch.setattr(cs_agent_tools, "handle_whatsapp_audio_transcription",
                        lambda *a, **kw: "ticket transcript")
    _send(client, {"from": "96170123456", "id": "wamid.VT", "type": "audio",
                   "audio": {"id": "MEDIA_VT"}})
    with app.app_context():
        ticket = appmod.SupportTicket.query.filter_by(tenant_id=env["tid"]).one()
        assert "Incoming WhatsApp message:\n\n[رسالة صوتية]: ticket transcript\n\n" in ticket.description
    assert env["ai_calls"] == []


@pytest.mark.parametrize("active", [True, False])
def test_webhook_defers_network_work_until_background_runs(app, client, env, monkeypatch, active):
    # Queue tasks without running them: any inline STT/Graph call fails immediately.
    queued = []
    monkeypatch.setattr(wi, "run_background",
                        lambda app, fn, pool=None: queued.append(fn))
    def unexpected(*args, **kwargs):
        pytest.fail("network work ran inside the webhook")
    monkeypatch.setattr(cs_agent_tools, "handle_whatsapp_audio_transcription", unexpected)
    monkeypatch.setattr(appmod.requests, "post", unexpected)
    with app.app_context():
        settings = appmod.WhatsAppSettings.query.filter_by(tenant_id=env["tid"]).one()
        settings.auto_reply_message = "same canned text"
        appmod.db.session.add(appmod.CSAgentSettings(tenant_id=env["tid"], is_active=active))
        appmod.db.session.commit()
    message = {"from": "96170123456", "id": "wamid.DEFER", "type": "audio",
               "audio": {"id": "MEDIA_DEFER"}} if active else {
                   "from": "96170123456", "id": "wamid.DEFER", "type": "text", "text": {"body": "hi"}}
    assert _send(client, message).status_code == 200
    assert env["ai_calls"] == []
    monkeypatch.setattr(cs_agent_tools, "handle_whatsapp_audio_transcription",
                        lambda *a, **kw: "deferred transcript")
    monkeypatch.setattr(appmod.requests, "post", lambda *a, **kw: FakeResponse())
    # Execute after request teardown, in a fresh application context.
    for task in queued:
        with app.app_context():
            task()
    if active:
        assert env["ai_calls"][0]["incoming_text"] == "[رسالة صوتية]: deferred transcript"
    else:
        with app.app_context():
            msg = appmod.WhatsAppMessage.query.filter_by(sender="system").one()
            settings = appmod.WhatsAppSettings.query.filter_by(tenant_id=env["tid"]).one()
            assert msg.text == settings.auto_reply_message
            assert msg.wa_message_id == "wamid.OUT1"


def test_outbound_does_not_regress_conversation_preview(app, client, env, monkeypatch):
    from datetime import datetime, timedelta
    with app.app_context():
        conv = wi.upsert_conversation(appmod, env["tid"], "96170123456")
        now = datetime.utcnow()
        conv.last_message_at = now + timedelta(seconds=1)
        conv.last_message_preview = "newer inbound"
        monkeypatch.setattr(wi, "_now", lambda: now)
        wi.record_outbound(appmod, conv, sender="system", msg_type="text", text="canned")
        appmod.db.session.commit()
        assert conv.last_message_at == now + timedelta(seconds=1)
        assert conv.last_message_preview == "newer inbound"
