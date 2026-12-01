"""CS agent reply regression coverage."""
from datetime import datetime
from unittest.mock import Mock

import pytest
import app as appmod
import cs_agent_tools as cs
import whatsapp_inbox as wi
from tests.inbox_helpers import setup_wa_tenant, signed_post, wa_payload, FakeResponse


@pytest.fixture
def env(app, client, monkeypatch):
    _, tid = setup_wa_tenant(app, client, 'Cedar Net', 'v2_admin', 'PN_V2')
    monkeypatch.setattr(wi, 'SYNC_BACKGROUND_TASKS', True)
    monkeypatch.setattr(appmod, 'send_push_notification', lambda *a, **kw: 0)
    sends = []
    def post(url, **kw):
        sends.append(kw.get('json'))
        return FakeResponse(body={'messages': [{'id': f'out{len(sends)}'}]})
    monkeypatch.setattr(cs.requests, 'post', post)
    return tid, sends


def run(tid, text='unmatched question', voice=False):
    settings = appmod.WhatsAppSettings.query.filter_by(tenant_id=tid).one()
    return cs.handle_whatsapp_cs_ai_reply(appmod, tid, '96170123456', None, text,
                                          is_voice=voice, settings=settings)


@pytest.mark.parametrize('kind', ['reaction', 'sticker', 'unsupported', 'system', 'ephemeral'])
@pytest.mark.parametrize('auto_reply_enabled', [True, False])
def test_webhook_skip(app, client, env, monkeypatch, kind, auto_reply_enabled):
    tid, _ = env
    with app.app_context():
        settings = appmod.WhatsAppSettings.query.filter_by(tenant_id=tid).one()
        settings.auto_reply_enabled = auto_reply_enabled
        appmod.db.session.commit()
    calls = Mock(return_value={'reply_text': 'ok'})
    monkeypatch.setattr(cs, 'handle_whatsapp_cs_ai_reply', calls)
    monkeypatch.setattr(cs, 'download_meta_media', lambda *a, **kw: (b'x', 'image/webp'))
    msg = {'from': '96170123456', 'id': 'in1', 'type': kind, kind: {'id': 'media'}}
    assert signed_post(client, wa_payload('PN_V2', [msg]), 's3cret').status_code == 200
    calls.assert_not_called()
    with app.app_context():
        assert appmod.WhatsAppMessage.query.filter_by(wa_message_id='in1').count() == 1
        if not auto_reply_enabled:
            assert appmod.WhatsAppConversation.query.one().attention_reason == 'ai_inactive'


def test_normalization_and_speech():
    assert cs._normalize_reply('منيح ١٢!  👍') == cs._normalize_reply('منـيح 99.')
    cleaned = cs._clean_for_speech('**منيح** 👍 https://example.com\nرقم تذكرة المتابعة: 123\nفيك تحكي')
    assert cleaned == 'منيح فيك تحكي'


def test_fallback_once_and_transcription(app, env):
    tid, sends = env
    with app.app_context():
        for _ in range(3):
            run(tid)
        assert len(sends) == 1
        assert cs.FALLBACK_REPLY in sends[0]['text']['body']
        conv = appmod.WhatsAppConversation.query.one()
        assert conv.needs_attention


def test_voice_transcription_once(app, env, monkeypatch):
    tid, sends = env
    monkeypatch.setattr(cs, 'synthesize_speech_elevenlabs', lambda *a, **kw: None)
    with app.app_context():
        run(tid, '[AUDIO message received]', True)
        run(tid, '[AUDIO message received]', True)
        assert len(sends) == 1
        assert cs.TRANSCRIPTION_REPLY == sends[0]['text']['body']


@pytest.mark.parametrize('voice_ok', [True, False])
def test_voice_only_or_text_fallback(app, env, monkeypatch, voice_ok):
    tid, sends = env
    monkeypatch.setattr(cs, 'synthesize_speech_elevenlabs', lambda *a, **kw: b'audio')
    monkeypatch.setattr(cs, 'send_whatsapp_voice', lambda *a, **kw: 'voice1' if voice_ok else False)
    monkeypatch.setattr(wi, '_store_ai_voice', lambda *a: None)
    with app.app_context():
        run(tid, 'hello', True)
        assert len(sends) == (0 if voice_ok else 1)
        rows = appmod.WhatsAppMessage.query.filter_by(sender='ai').all()
        assert len(rows) == 1
        assert rows[0].status != 'failed'
        assert (rows[0].text or rows[0].transcript)


def test_retry_duplicate_and_success_reset(app, env, monkeypatch):
    tid, sends = env
    brain = Mock(side_effect=[None, {'reply_text': 'منيح 12!'}, {'reply_text': 'منيح 99.'}])
    monkeypatch.setattr(cs, 'query_gemini_agent', brain)
    with app.app_context():
        appmod.db.session.add(appmod.CSAgentSettings(tenant_id=tid, gemini_api_key='fake'))
        appmod.db.session.commit()
        run(tid)
        assert brain.call_count == 2
        run(tid, 'another')
        assert len(sends) == 1
        assert appmod.WhatsAppConversation.query.one().needs_attention


def test_history_and_prompt(app, env):
    tid, _ = env
    with app.app_context():
        conv = wi.upsert_conversation(appmod, tid, '96170123456')
        for i in range(15):
            appmod.db.session.add(appmod.WhatsAppMessage(tenant_id=tid, conversation_id=conv.id,
                direction='in' if i % 2 == 0 else 'out', sender='customer' if i % 2 == 0 else 'admin',
                msg_type='text', text=str(i), created_at=datetime.utcnow()))
        appmod.db.session.commit()
        history = cs._conversation_history(appmod, tid, '96170123456')
        assert len(history) == 12
        assert history[0]['transcript'] == '2'
        assert history[-1]['transcript'] == '[موظف]: 13'
        prompt = cs._build_gemini_system_instruction(appmod, tid, None, 'hello', False, is_first_turn=False)
        for word in ('شو', 'هلق', 'بدك', 'منيح', 'ما في مشكلة', 'يرجى', 'سوف', 'حضرتكم', 'بلا تحية وبلا لائحة خدمات'):
            assert word in prompt
        first_prompt = cs._build_gemini_system_instruction(appmod, tid, None, 'hello', False)
        assert 'فيكي تبلّشي بتحية قصيرة' in first_prompt
        assert 'بلا تحية وبلا لائحة خدمات' not in first_prompt
        result = cs.process_customer_message_ai(appmod, tid, None, 'مين انتي')
        assert 'Cedar Net' in result['reply_text'] and 'DeltaNet' not in result['reply_text']

def test_silent_inbound_messages_do_not_lose_fallback(app, env):
    tid, sends = env
    with app.app_context():
        run(tid)
        conv = appmod.WhatsAppConversation.query.one()
        for i in range(18):
            appmod.db.session.add(appmod.WhatsAppMessage(tenant_id=tid, conversation_id=conv.id,
                direction='in', sender='customer', msg_type='text', text=f'question {i}'))
        appmod.db.session.commit()
        run(tid)
        assert len(sends) == 1
        wi.record_outbound(appmod, conv, sender='admin', msg_type='text', text='شو المشكلة؟')
        appmod.db.session.commit()
        run(tid, '[AUDIO message received]', True)
        assert len(sends) == 2


def test_successful_ai_resets_fallback(app, env, monkeypatch):
    tid, sends = env
    with app.app_context():
        run(tid)
        appmod.db.session.add(appmod.CSAgentSettings(tenant_id=tid, gemini_api_key='fake'))
        appmod.db.session.commit()
        brain = Mock(side_effect=[{'reply_text': 'لقيت حسابك، خطك شغّال.'}, None, None])
        monkeypatch.setattr(cs, 'query_gemini_agent', brain)
        run(tid)
        run(tid)
        assert len(sends) == 3


def test_media_ack_once(app, env):
    tid, sends = env
    with app.app_context():
        run(tid, '[IMAGE message received]')
        run(tid, '[DOCUMENT message received]')
        assert len(sends) == 1
        assert sends[0]['text']['body'] == cs.MEDIA_REPLY


def test_gemini_gets_twelve_messages_with_roles(app, env, monkeypatch):
    from tests.test_cs_agent_gemini_brain import _text_only_response
    tid, _ = env
    client = Mock()
    client.models.generate_content.return_value = _text_only_response('منيح')
    monkeypatch.setattr('google.genai.Client', lambda **kw: client)
    with app.app_context():
        history = [{'direction': 'in' if i % 2 == 0 else 'out', 'transcript': str(i)} for i in range(14)]
        assert cs.query_gemini_agent(appmod, tid, 'fake', 'latest', '96170123456', recent_history=history)
        contents = client.models.generate_content.call_args.kwargs['contents']
        assert len(contents) == 13
        assert [m.role for m in contents[:12]] == ['user', 'model'] * 6
        assert contents[0].parts[0].text == '2'
        assert 'بلا تحية وبلا لائحة خدمات' in client.models.generate_content.call_args.kwargs['config'].system_instruction


def test_history_logs_fallback_and_isolation(app, env):
    tid, _ = env
    with app.app_context():
        session = appmod.CSAgentSession(tenant_id=tid, channel='whatsapp', caller_identifier='96170123456', state='active')
        appmod.db.session.add(session)
        appmod.db.session.flush()
        for i in range(14):
            appmod.db.session.add(appmod.CSAgentMessageLog(tenant_id=tid, session_id=session.id,
                direction='in' if i % 2 == 0 else 'out', transcript=str(i)))
        appmod.db.session.commit()
        history = cs._conversation_history(appmod, tid, '96170123456')
        assert len(history) == 12 and history[0]['transcript'] == '2'
        assert cs._conversation_history(appmod, tid, '96170999999') == []

def test_voice_speech_cleaned_before_synthesis(app, env, monkeypatch):
    tid, sends = env
    tts = Mock(return_value=b'audio')
    monkeypatch.setattr(cs, 'synthesize_speech_elevenlabs', tts)
    monkeypatch.setattr(cs, 'send_whatsapp_voice', lambda *a, **kw: 'voice-clean')
    monkeypatch.setattr(wi, '_store_ai_voice', lambda *a: None)
    monkeypatch.setattr(cs, 'query_gemini_agent', lambda *a, **kw: {
        'reply_text': '**خطك شغّال** 👍 https://example.com\nرقم تذكرة المتابعة: 123'})
    with app.app_context():
        appmod.db.session.add(appmod.CSAgentSettings(tenant_id=tid, gemini_api_key='fake'))
        appmod.db.session.commit()
        run(tid, '[رسالة صوتية]: شو وضع الخط؟', True)
        assert tts.call_args.args[0] == 'خطك شغّال'
        row = appmod.WhatsAppMessage.query.filter_by(sender='ai').one()
        assert 'https://example.com' in row.transcript
        assert sends == []


def test_retry_after_exception(app, env, monkeypatch):
    tid, sends = env
    brain = Mock(side_effect=[RuntimeError('temporary'), {'reply_text': 'خطك شغّال هلق.'}])
    monkeypatch.setattr(cs, 'query_gemini_agent', brain)
    with app.app_context():
        appmod.db.session.add(appmod.CSAgentSettings(tenant_id=tid, gemini_api_key='fake'))
        appmod.db.session.commit()
        run(tid)
        assert brain.call_count == 2 and len(sends) == 1

@pytest.mark.parametrize('text,intent', [('شو رصيدي', 'balance_inquiry'),
    ('ايمتى بيخلص', 'expiry_inquiry'), ('شو باقتي', 'plan_inquiry'), ('ما في نت', 'connection_issue')])
def test_specific_rules_use_spoken_lebanese(app, env, monkeypatch, text, intent):
    from types import SimpleNamespace
    tid, _ = env
    monkeypatch.setattr(cs, 'get_customer_status', lambda *a: {
        'balance_due': 10, 'days_left': 4, 'expiry_date': '2026-12-05',
        'plan_name': 'Fiber', 'plan_price': 20, 'is_subscription_active': True})
    monkeypatch.setattr(cs, 'send_payment_link', lambda *a: {'payment_url': 'https://example.com'})
    monkeypatch.setattr(cs, 'network_diagnostic', lambda *a, **kw: {'diagnosis_ar': 'خطك شغّال.'})
    with app.app_context():
        result = cs.process_customer_message_ai(appmod, tid, SimpleNamespace(id=1, name='Rami'), text,
                                                is_new_session=False)
        assert result['intent'] == intent
        for forbidden in ('يرجى', 'سوف', 'حضرتكم', 'وسيقوم', 'أهلاً', 'DeltaNet'):
            assert forbidden not in result['reply_text']
