"""The "Message Templates" editor (wa_messages.py): a new wording goes to Meta
under a new name, the old template keeps sending until Meta approves it, and
each tenant sees and changes only its own messages. Meta is faked throughout."""
import hashlib
import hmac
import importlib.util
import json
import os

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

import app as appmod
import wa_messages
import wa_standard_templates as wst
from tests.conftest import auth_headers, make_tenant

T, S = appmod.WhatsAppTemplate, appmod.WhatsAppSettings
NEW_BODY = "Hello {customer_name}! We got ${amount}, balance ${balance}. See you soon."
ARABIC = "عزيزي {customer_name}، استلمنا دفعتك ${amount}. رصيدك الحالي ${balance}. شكراً لك!"


class Resp:
    def __init__(self, body, status=200):
        self.status_code, self.ok, self._b = status, 200 <= status < 300, body
        self.text = json.dumps(body)

    def json(self):
        return self._b


class FakeMeta:
    """Meta's Graph API for one or more WhatsApp accounts."""

    def __init__(self):
        self.templates, self.sent, self.create_status, self.error, self.gets = {}, [], "PENDING", None, []

    def post(self, url, headers=None, json=None, timeout=None, **_):
        if url.endswith("/message_templates"):
            if self.error:
                return Resp({"error": {"error_user_msg": self.error}}, 400)
            waba = url.split("/")[-2]
            tpl = dict(json, id="M%d" % (len(self.templates) + 1), status=self.create_status)
            self.templates[(waba, json["name"], json["language"])] = tpl
            return Resp({"id": tpl["id"], "status": tpl["status"]})
        if url.endswith("/messages"):
            self.sent.append(json)
            return Resp({"messages": [{"id": "wamid.1"}]})
        return Resp({"success": True})

    def get(self, url, headers=None, timeout=None, **_):
        self.gets.append(url)
        waba = url.split("/message_templates")[0].split("/")[-1]
        rows = [t for (w, _, _), t in self.templates.items() if w == waba]
        if "name=" in url:
            rows = [t for t in rows if t["name"] == url.split("name=")[1]]
        return Resp({"data": rows})

    def add(self, waba, name, body, status="APPROVED", language="en", **extra):
        self.templates[(waba, name, language)] = dict(
            {"id": "X-" + name, "name": name, "language": language, "category": "UTILITY", "status": status,
             "components": [{"type": "BODY", "text": body}]}, **extra)


@pytest.fixture
def meta(monkeypatch):
    fake = FakeMeta()
    monkeypatch.setattr(appmod.requests, "post", fake.post)
    monkeypatch.setattr(appmod.requests, "get", fake.get)
    appmod._template_def_cache.clear()
    yield fake
    appmod._template_def_cache.clear()


def _tenant(client, user, waba="WABA", language="en", templates=(), **settings):
    hdr = make_tenant(client, "Biz " + user, user)
    tid = appmod.User.query.filter_by(username=user).first().tenant_id
    appmod.db.session.get(appmod.Tenant, tid).plan = "pro"
    appmod.db.session.add(S(tenant_id=tid, mode="api", enabled=True, phone_number_id="PN" + waba,
                            business_account_id=waba, access_token="tok", app_secret="sec",
                            template_language=language, **settings))
    for name, body in templates:
        appmod.db.session.add(T(tenant_id=tid, name=name, language=language, category="UTILITY",
                                status="APPROVED", components=[{"type": "BODY", "text": body}]))
    appmod.db.session.commit()
    return hdr, tid


def _settings(tid):
    appmod.db.session.expire_all()
    return S.query.filter_by(tenant_id=tid).one()


def _message(client, hdr, key):
    r = client.get("/api/whatsapp/messages", headers=hdr)
    assert r.status_code == 200, r.get_json()
    return next(m for m in r.get_json()["messages"] if m["key"] == key)


def _edit(client, hdr, key="payment_paid", body=NEW_BODY, **extra):
    return client.post("/api/whatsapp/messages/" + key, headers=hdr, json=dict({"body": body}, **extra))


def _webhook(client, waba, name, event, language="en", secret="sec", **extra):
    raw = json.dumps({"entry": [{"id": waba, "changes": [{"field": "message_template_status_update", "value": dict(
        {"event": event, "message_template_name": name, "message_template_language": language}, **extra)}]}]}).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post("/api/whatsapp/webhook", data=raw, content_type="application/json",
                       headers={"X-Hub-Signature-256": sig})


def _send(tid, event="payment_paid", context=None):
    cust = appmod.Customer(tenant_id=tid, name="Ali", phone="96170123456", balance=5,
                           whatsapp_notifications_enabled=True)
    return appmod.send_whatsapp_message(cust, event, context or {"amount": 10, "balance": 5})


def _sent_text(meta, waba="WABA"):
    """The last message as the customer reads it."""
    tpl = meta.sent[-1]["template"]
    body = meta.templates[(waba, tpl["name"], tpl["language"]["code"])]["components"]
    text = next(c for c in body if c["type"] == "BODY")["text"]
    params = next((c["parameters"] for c in tpl.get("components", []) if c["type"] == "body"), [])
    for i, p in enumerate(params, 1):
        text = text.replace("{{%d}}" % i, p["text"])
    return text


# ---- the list ---------------------------------------------------------------

def test_lists_every_message_the_app_sends(app, client, meta):
    hdr, _ = _tenant(client, "ed_list")
    data = client.get("/api/whatsapp/messages", headers=hdr).get_json()
    assert [m["key"] for m in data["messages"]] == list(wst.CATALOG)
    assert {"subscription_created", "payment_link", "reseller_credit_added", "reseller_discount_applied",
            "reseller_customer_renewed", "reseller_payment_collected"} <= {m["key"] for m in data["messages"]}
    assert data["can_edit"] is True
    assert all(m["label"] and m["when"] and m["current"] is None for m in data["messages"])


def test_own_template_is_shown_with_named_variables(app, client, meta):
    hdr, _ = _tenant(client, "ed_own", template_payment_paid="my_paid",
                     templates=[("my_paid", "Hi {{1}}, got {{2}}$ (left: {{3}}) {{4}} ok")])
    cur = _message(client, hdr, "payment_paid")["current"]
    assert cur["body"] == "Hi {customer_name}, got {amount}$ (left: {balance}) {{4}} ok"
    assert cur["status"] == "APPROVED" and cur["name"] == "my_paid"


def test_parts_the_editor_cannot_carry_are_named(app, client, meta):
    hdr, tid = _tenant(client, "ed_media")
    appmod.db.session.add(T(tenant_id=tid, name="payment_link", language="en", category="UTILITY", status="APPROVED",
                            components=[{"type": "HEADER", "format": "IMAGE"}, {"type": "BODY", "text": "Pay here."},
                                        {"type": "BUTTONS", "buttons": [
                                            {"type": "URL", "text": "Pay bill", "url": "https://x/pay?token={{1}}"},
                                            {"type": "QUICK_REPLY", "text": "Help"}]}]))
    appmod.db.session.commit()
    cur = _message(client, hdr, "payment_link")["current"]
    assert cur["buttons"] == [{"type": "URL", "text": "Pay bill"}]
    assert cur["unsupported"] == ["the picture at the top", "its button"]


# ---- switching over -----------------------------------------------------------

def test_old_text_is_sent_until_meta_approves(app, client, meta):
    hdr, tid = _tenant(client, "ed_switch", templates=[("payment_confirmation", "Dear {{1}}, paid {{2}}, left {{3}}.")])
    meta.add("WABA", "payment_confirmation", "Dear {{1}}, paid {{2}}, left {{3}}.")

    r = _edit(client, hdr, body="Balance now ${balance}, paid ${amount}. Thanks {customer_name}!")
    assert r.status_code == 200, r.get_json()
    msg = r.get_json()["message"]
    assert msg["pending"]["status"] == "PENDING" and msg["current"]["name"] == "payment_confirmation"
    new_name = msg["pending"]["name"]
    assert new_name != "payment_confirmation"
    _send(tid)
    assert _sent_text(meta) == "Dear Ali, paid 10.00, left 5.00."

    meta.templates[("WABA", new_name, "en")]["status"] = "APPROVED"
    assert _webhook(client, "WABA", new_name, "APPROVED").status_code == 200
    assert _settings(tid).template_payment_paid == new_name
    msg = _message(client, hdr, "payment_paid")
    assert msg["pending"] is None and msg["current"]["name"] == new_name
    _send(tid)
    assert _sent_text(meta) == "Balance now $5.00, paid $10.00. Thanks Ali!"


def test_sync_switches_when_the_webhook_was_missed(app, client, meta):
    hdr, tid = _tenant(client, "ed_sync")
    new_name = _edit(client, hdr).get_json()["message"]["pending"]["name"]
    assert client.post("/api/whatsapp/templates/sync", headers=hdr).status_code == 200
    assert _settings(tid).template_payment_paid == "payment_confirmation"
    meta.templates[("WABA", new_name, "en")]["status"] = "APPROVED"
    assert client.post("/api/whatsapp/templates/sync", headers=hdr).status_code == 200
    assert _settings(tid).template_payment_paid == new_name


def test_hourly_check_switches_without_anyone_looking(app, client, meta):
    hdr, tid = _tenant(client, "ed_job")
    _, other = _tenant(client, "ed_job2", waba="WABA2")
    new_name = _edit(client, hdr).get_json()["message"]["pending"]["name"]
    meta.templates[("WABA", new_name, "en")]["status"] = "APPROVED"
    meta.gets.clear()
    wa_messages.check_pending(appmod)
    assert _settings(tid).template_payment_paid == new_name
    assert not any("WABA2" in u for u in meta.gets)      # nothing waiting there
    meta.gets.clear()
    wa_messages.check_pending(appmod)
    assert meta.gets == []                                # nothing waiting any more


def test_approved_at_once_switches_at_once(app, client, meta):
    hdr, tid = _tenant(client, "ed_fast")
    meta.create_status = "APPROVED"
    msg = _edit(client, hdr).get_json()["message"]
    assert msg["pending"] is None and _settings(tid).template_payment_paid == msg["current"]["name"]


def test_rejection_keeps_the_old_text_and_shows_the_reason(app, client, meta):
    hdr, tid = _tenant(client, "ed_rej", templates=[("payment_confirmation", "Dear {{1}}, paid {{2}}, left {{3}}.")])
    new_name = _edit(client, hdr).get_json()["message"]["pending"]["name"]
    _webhook(client, "WABA", new_name, "REJECTED", reason="INVALID_FORMAT", rejection_info={
        "reason": "Two parameters are adjacent.", "recommendation": "Add text between them."})
    msg = _message(client, hdr, "payment_paid")
    assert _settings(tid).template_payment_paid == "payment_confirmation"
    assert msg["pending"]["status"] == "REJECTED"
    assert msg["pending"]["rejected_reason"] == "Two parameters are adjacent. Add text between them."
    assert msg["pending"]["body"] == NEW_BODY           # still there to correct
    # A later sync, which only has Meta's short code, keeps the explanation.
    meta.templates[("WABA", new_name, "en")].update(status="REJECTED", rejected_reason="INVALID_FORMAT")
    client.post("/api/whatsapp/templates/sync", headers=hdr)
    assert _message(client, hdr, "payment_paid")["pending"]["rejected_reason"].startswith("Two parameters")


def test_rejection_code_from_sync_is_put_in_words(app, client, meta):
    hdr, tid = _tenant(client, "ed_rej2")
    new_name = _edit(client, hdr).get_json()["message"]["pending"]["name"]
    meta.templates[("WABA", new_name, "en")].update(status="REJECTED", rejected_reason="INCORRECT_CATEGORY")
    client.post("/api/whatsapp/templates/sync", headers=hdr)
    assert "doesn't fit this type of message" in _message(client, hdr, "payment_paid")["pending"]["rejected_reason"]


def test_a_newer_edit_replaces_the_one_in_review(app, client, meta):
    hdr, tid = _tenant(client, "ed_two")
    first = _edit(client, hdr).get_json()["message"]["pending"]["name"]
    second = _edit(client, hdr, body=NEW_BODY + " Bye!").get_json()["message"]["pending"]["name"]
    assert first != second
    _webhook(client, "WABA", first, "APPROVED")
    assert _settings(tid).template_payment_paid == "payment_confirmation"
    _webhook(client, "WABA", second, "APPROVED")
    assert _settings(tid).template_payment_paid == second


def test_discarding_keeps_the_old_text_even_if_meta_approves(app, client, meta):
    hdr, tid = _tenant(client, "ed_disc")
    name = _edit(client, hdr).get_json()["message"]["pending"]["name"]
    r = client.post("/api/whatsapp/messages/payment_paid/discard", headers=hdr)
    assert r.status_code == 200 and r.get_json()["message"]["pending"] is None
    _webhook(client, "WABA", name, "APPROVED")
    assert _settings(tid).template_payment_paid == "payment_confirmation"


def test_choosing_a_template_by_hand_overrides_the_edit(app, client, meta):
    hdr, tid = _tenant(client, "ed_hand")
    name = _edit(client, hdr).get_json()["message"]["pending"]["name"]
    # Saving the settings form unchanged is not a choice.
    client.post("/api/whatsapp-settings", headers=hdr, json={"template_payment_paid": "payment_confirmation"})
    assert _message(client, hdr, "payment_paid")["pending"] is not None
    client.post("/api/whatsapp-settings", headers=hdr, json={"template_payment_paid": "my_other"})
    _webhook(client, "WABA", name, "APPROVED")
    assert _settings(tid).template_payment_paid == "my_other"


def test_meta_refusal_changes_nothing(app, client, meta):
    hdr, tid = _tenant(client, "ed_err")
    kept = _edit(client, hdr).get_json()["message"]["pending"]["name"]
    meta.error = "Too many templates were created in the last hour."
    r = _edit(client, hdr, body=NEW_BODY + " Bye!")
    assert r.status_code == 400 and r.get_json()["error"] == meta.error
    assert _message(client, hdr, "payment_paid")["pending"]["name"] == kept


# ---- wording rules ------------------------------------------------------------

@pytest.mark.parametrize("body,needle", [
    ("Hello {customer_name}, thanks for ${amount}. Bye", "Missing variable {balance}"),
    (NEW_BODY + " {eta}.", "Unknown variable {eta}"),
    (NEW_BODY + " {{1}}.", "named variables"),
    ("", "empty"),
    (["x"], "must be text"),
])
def test_invalid_wording_never_reaches_meta(app, client, meta, body, needle):
    hdr, _ = _tenant(client, "ed_bad")
    r = _edit(client, hdr, body=body)
    assert r.status_code == 400 and needle in r.get_json()["error"]
    assert meta.templates == {}


def test_own_template_without_a_variable_can_be_reworded_without_it(app, client, meta):
    hdr, tid = _tenant(client, "ed_less", templates=[("subscription_renewal", "Hi {{1}}, plan {{2}} is on.")])
    msg = _message(client, hdr, "subscription_renewed")
    assert [v["key"] for v in msg["variables"] if v["required"]] == ["customer_name", "plan"]
    for body in ("Welcome back {customer_name}, {plan} is on.", "Hey {customer_name}, {plan} is active."):
        r = _edit(client, hdr, "subscription_renewed", body)
        assert r.status_code == 200, r.get_json()
        name = r.get_json()["message"]["pending"]["name"]
        meta.templates[("WABA", name, "en")]["status"] = "APPROVED"
        _webhook(client, "WABA", name, "APPROVED")
    _send(tid, "subscription_renewed", {"plan_name": "Gold", "expiry_date": "2026-12-01"})
    assert _sent_text(meta) == "Hey Ali, Gold is active."


def test_arabic_wording_is_sent_as_arabic(app, client, meta):
    hdr, tid = _tenant(client, "ed_ar")                    # default language is English
    msg = _edit(client, hdr, body=ARABIC, language="ar").get_json()["message"]
    assert msg["pending"]["body"] == ARABIC and msg["pending"]["language"] == "ar"
    name = msg["pending"]["name"]
    meta.templates[("WABA", name, "ar")]["status"] = "APPROVED"
    _webhook(client, "WABA", name, "APPROVED", language="ar")
    _send(tid)
    assert meta.sent[-1]["template"]["language"] == {"code": "ar"}
    assert _sent_text(meta) == "عزيزي Ali، استلمنا دفعتك $10.00. رصيدك الحالي $5.00. شكراً لك!"
    # Also when Meta's template details can't be read just now.
    assert wa_messages.language_for(appmod, _settings(tid), name) == "ar"


def test_webhook_language_with_a_hyphen_matches(app, client, meta):
    hdr, tid = _tenant(client, "ed_us", language="en_US")
    name = _edit(client, hdr).get_json()["message"]["pending"]["name"]
    _webhook(client, "WABA", name, "APPROVED", language="en-US")
    assert _settings(tid).template_payment_paid == name


@pytest.mark.parametrize("lang", ["Arabic", "en; drop", ""])
def test_unknown_language_code(app, client, meta, lang):
    hdr, _ = _tenant(client, "ed_lang")
    r = _edit(client, hdr, language=lang)
    assert (r.status_code == 200) if not lang else (r.status_code == 400 and "language" in r.get_json()["error"])


# ---- reseller, new subscription, payment link ------------------------------------

@pytest.mark.parametrize("event,body,context,text", [
    ("reseller_credit_added", "Balance ${balance} after adding ${amount} today.",
     {"amount": 25, "balance": 80}, "Balance $80.00 after adding $25.00 today."),
    ("reseller_discount_applied", "You saved ${amount}, balance ${balance}. Enjoy!",
     {"amount": 5, "balance": 85}, "You saved $5.00, balance $85.00. Enjoy!"),
    ("reseller_customer_renewed", "Balance ${balance}: we renewed {customer_name} today.",
     {"customer_name": "Rana", "balance": 60}, "Balance $60.00: we renewed Rana today."),
    ("reseller_payment_collected", "Got ${amount}, balance ${balance}. Thanks!",
     {"amount": 20, "balance": 0}, "Got $20.00, balance $0.00. Thanks!"),
])
def test_reseller_messages_can_be_reworded(app, client, meta, event, body, context, text):
    hdr, tid = _tenant(client, "ed_res")
    meta.add("WABA", event, "Old {{1}} {{2}} text")
    appmod.send_reseller_whatsapp(tid, 1, "Res", "96170111222", event, context)
    assert meta.sent[-1]["template"]["name"] == event       # the name that used to be fixed
    meta.create_status = "APPROVED"
    assert _edit(client, hdr, event, body).status_code == 200
    appmod.send_reseller_whatsapp(tid, 1, "Res", "96170111222", event, context)
    assert _sent_text(meta) == text


def test_reseller_name_falls_back_after_the_migration(app, client, meta):
    _, tid = _tenant(client, "ed_null")
    appmod.db.session.execute(appmod.db.text(
        "UPDATE whats_app_settings SET template_reseller_credit_added = NULL"))
    appmod.db.session.commit()
    appmod.send_reseller_whatsapp(tid, 1, "Res", "96170111222", "reseller_credit_added", {"amount": 1, "balance": 2})
    assert meta.sent[-1]["template"]["name"] == "reseller_credit_added"


def test_payment_link_keeps_its_button(app, client, meta):
    hdr, tid = _tenant(client, "ed_pay")
    meta.create_status = "APPROVED"
    r = _edit(client, hdr, "payment_link", "ادفع اشتراكك عبر الزر أدناه.", language="ar",
              buttons=[{"type": "URL", "text": "ادفع الآن", "url": "https://evil.example/{{1}}"}])
    assert r.status_code == 200, r.get_json()
    tpl = next(iter(meta.templates.values()))
    button = next(c for c in tpl["components"] if c["type"] == "BUTTONS")["buttons"][0]
    assert button["text"] == "ادفع الآن" and button["url"].endswith("/pay?token={{1}}") and "evil" not in button["url"]
    _send(tid, "payment_link", {"view_token": "TOK"})
    assert meta.sent[-1]["template"]["components"] == [
        {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": "TOK"}]}]


# ---- "Add variable": details beyond the message's own --------------------------------

def _customer(tid, **extra):
    plan = appmod.SubscriptionPlan(tenant_id=tid, name="Gold", price=30, billing_cycle="monthly")
    appmod.db.session.add(plan)
    appmod.db.session.flush()
    fields = dict(name="Ali", phone="96170123456", address="Main  St,\n floor 2", balance=-25, discount=5,
                  subscription_start_date=appmod.datetime(2026, 11, 1),
                  subscription_expiry_date=appmod.datetime(2026, 12, 1), notes="SECRET-NOTE",
                  pppoe_username="SECRET-LOGIN", subscription_plan_id=plan.id)
    cust = appmod.Customer(tenant_id=tid, **dict(fields, **extra))
    appmod.db.session.add(cust)
    appmod.db.session.commit()
    return cust


def _business(tid, **fields):
    b = appmod.BusinessSettings.query.filter_by(tenant_id=tid).first()
    if b is None:
        b = appmod.BusinessSettings(tenant_id=tid, business_name="Biz", address="", mobile="")
        appmod.db.session.add(b)
    for k, v in fields.items():
        setattr(b, k, v)
    appmod.db.session.commit()


CONTEXTS = {
    "payment_paid": {"amount": 10, "balance": 5}, "payment_link": {"view_token": "TOK", "amount": 25, "currency": "USD"},
    "bulk_outage": {"message": "Fiber cut"}, "bulk_maintenance": {"location": "Hamra", "estimated_time": "2 hours"},
    "bulk_feature": {"message": "Speed"}, "bulk_offer": {"message": "Sale"},
    "subscription_created": {"plan_name": "Gold", "expiry_date": "2026-12-01", "balance": -25},
    "subscription_renewed": {"expiry_date": "2026-12-01"},
}


@pytest.mark.parametrize("key", [k for k in wst.CATALOG if not k.startswith("forward_")])
def test_every_offered_variable_is_really_filled(app, client, meta, key):
    hdr, tid = _tenant(client, "ed_x_" + key[:20], template_bulk_outage="outage_alert")
    _business(tid, business_name="DeltaNet", mobile="01 222 333", address="Tyre", email="a@b.co", website="b.co")
    meta.create_status = "APPROVED"
    offered = [v for v in _message(client, hdr, key)["variables"]]
    assert all(v["example"] and v["label"] and v.get("available", True) for v in offered)
    body = "Start " + " ".join("%s={%s};" % (v["key"], v["key"]) for v in offered) + " end."
    r = _edit(client, hdr, key, body)
    assert r.status_code == 200, r.get_json()
    if key.startswith("reseller_"):
        appmod.send_reseller_whatsapp(tid, 1, "Samir", "96170111222", key,
                                      {"amount": 10, "balance": 5, "customer_name": "Ali"})
    else:
        res = appmod.send_whatsapp_message(_customer(tid), key, CONTEXTS.get(key, {}))
        assert res["success"], res
    text = _sent_text(meta)
    values = dict(p.split("=", 1) for p in text[len("Start "):-len("; end.")].split("; "))
    assert set(values) == {v["key"] for v in offered}
    assert "SECRET" not in text and "not set" not in text and not {"", "-", "N/A"} & set(values.values())
    expected = {"business_name": "DeltaNet", "business_phone": "01 222 333", "business_address": "Tyre",
                "business_email": "a@b.co", "business_website": "b.co", "reseller_name": "Samir",
                "customer_name": "Ali", "customer_phone": "96170123456", "customer_address": "Main St, floor 2",
                "plan": "Gold", "plan_price": "$25.00", "start_date": "2026-11-01", "expiry_date": "2026-12-01",
                "bill_amount": "$25.00"}
    assert {k: v for k, v in values.items() if k in expected} == {k: expected[k] for k in values if k in expected}


def test_payment_link_with_variables_still_opens_the_right_page(app, client, meta):
    hdr, tid = _tenant(client, "ed_payv")
    meta.create_status = "APPROVED"
    assert _edit(client, hdr, "payment_link", "Hi {customer_name}, {bill_amount} is due. Pay below.").status_code == 200
    appmod.send_whatsapp_message(_customer(tid), "payment_link", {"view_token": "TOK", "amount": 1500000, "currency": "LBP"})
    assert _sent_text(meta) == "Hi Ali, 1,500,000 LBP is due. Pay below."
    assert meta.sent[-1]["template"]["components"][-1]["parameters"] == [{"type": "text", "text": "TOK"}]


@pytest.mark.parametrize("language,words", [("en", "not set"), ("ar", "غير محدد"), ("fr", "non renseigné")])
def test_a_customer_without_the_detail_gets_words_not_a_dash(app, client, meta, language, words):
    hdr, tid = _tenant(client, "ed_none_" + language)
    meta.create_status = "APPROVED"
    assert _edit(client, hdr, body=NEW_BODY + " Address: {customer_address}, ok.", language=language).status_code == 200
    appmod.send_whatsapp_message(_customer(tid, address=" "), "payment_paid", {"amount": 10, "balance": 5})
    assert _sent_text(meta).endswith("Address: %s, ok." % words)


def test_phone_numbers_stay_readable_among_arabic_words(app, client, meta):
    hdr, tid = _tenant(client, "ed_tel", language="ar")
    _business(tid, mobile="01 222 333")
    meta.create_status = "APPROVED"
    assert _edit(client, hdr, body=ARABIC + " اتصل على {business_phone} الآن.", language="ar").status_code == 200
    _send(tid)
    assert _sent_text(meta).endswith("اتصل على 01222333 الآن.")


def test_business_details_not_filled_in_cannot_be_picked(app, client, meta):
    hdr, tid = _tenant(client, "ed_biz")
    _business(tid, mobile="01 222 333", email=None)
    offered = {v["key"]: v for v in _message(client, hdr, "payment_paid")["variables"]}
    assert offered["business_phone"]["available"] and offered["business_phone"]["example"] == "01 222 333"
    assert not offered["business_email"]["available"]
    r = _edit(client, hdr, body=NEW_BODY + " Write to {business_email} now.")
    assert r.status_code == 400 and "Business Details" in r.get_json()["error"] and meta.templates == {}
    r = client.put("/api/whatsapp/messages/manual/deeplink_msg_payment", headers=hdr, json={"text": "Mail {business_email}!"})
    assert r.status_code == 400 and "Business Details" in r.get_json()["error"]


@pytest.mark.parametrize("key,body,needle", [
    ("payment_paid", NEW_BODY + " {customer_phone} {plan} ok.", "words between {customer_phone} and {plan}"),
    ("payment_paid", NEW_BODY + " {bill_amount} ok.", "Unknown variable {bill_amount}"),
    ("payment_paid", NEW_BODY + " {plan}, {plan} ok.", "more than once"),
    ("payment_paid", NEW_BODY + " {notes} ok.", "Unknown variable {notes}"),
    ("reseller_credit_added", "Hi, {amount}, {balance}, {customer_phone} ok.", "Unknown variable {customer_phone}"),
    ("forward_alert", "Customer {customer} says {message}, {business_name} ok.", "Unknown variable {business_name}"),
])
def test_extra_variables_that_cannot_be_used(app, client, meta, key, body, needle):
    hdr, _ = _tenant(client, "ed_cannot")
    r = _edit(client, hdr, key, body)
    assert r.status_code == 400 and needle in r.get_json()["error"] and meta.templates == {}


def test_an_edited_message_reopens_with_its_extra_variables(app, client, meta):
    hdr, _ = _tenant(client, "ed_reopen")
    body = NEW_BODY.replace("See you", "Your plan is {plan}. See you")
    assert _edit(client, hdr, body=body).get_json()["message"]["pending"]["body"] == body


def test_business_details_come_from_the_right_tenant(app, client, meta):
    a, tid_a = _tenant(client, "ed_ba", waba="WA")
    b, tid_b = _tenant(client, "ed_bb", waba="WB")
    _business(tid_a, business_name="Alpha")
    _business(tid_b, business_name="Beta")
    meta.create_status = "APPROVED"
    for hdr in (a, b):
        assert _edit(client, hdr, body=NEW_BODY + " From {business_name}.").status_code == 200
    _send(tid_a)
    assert _sent_text(meta, "WA").endswith("From Alpha.")
    _send(tid_b)
    assert _sent_text(meta, "WB").endswith("From Beta.")


# ---- tenants stay apart -----------------------------------------------------------

def test_tenants_see_and_change_only_their_own(app, client, meta):
    a, tid_a = _tenant(client, "ed_a", waba="WA", templates=[("payment_confirmation", "A {{1}} {{2}} {{3}} a")])
    b, tid_b = _tenant(client, "ed_b", waba="WB", templates=[("payment_confirmation", "B {{1}} {{2}} {{3}} b")])
    name = _edit(client, a).get_json()["message"]["pending"]["name"]
    msg_b = _message(client, b, "payment_paid")
    assert msg_b["pending"] is None and msg_b["current"]["body"].startswith("B ")
    assert client.post("/api/whatsapp/messages/payment_paid/discard", headers=b).status_code == 200
    assert _message(client, a, "payment_paid")["pending"]["name"] == name
    # An approval for B's account never touches A, nor A's for B.
    _webhook(client, "WB", name, "APPROVED")
    assert _settings(tid_a).template_payment_paid == _settings(tid_b).template_payment_paid == "payment_confirmation"
    _webhook(client, "WA", name, "APPROVED")
    assert _settings(tid_a).template_payment_paid == name
    assert _settings(tid_b).template_payment_paid == "payment_confirmation"


def test_forged_webhook_does_not_switch(app, client, meta):
    hdr, tid = _tenant(client, "ed_forge")
    name = _edit(client, hdr).get_json()["message"]["pending"]["name"]
    assert _webhook(client, "WABA", name, "APPROVED", secret="wrong").status_code == 401
    assert _settings(tid).template_payment_paid == "payment_confirmation"


def test_only_admins(app, client, meta):
    _tenant(client, "ed_admin")
    hdr = auth_headers(client, "ed_cashier", role="cashier")
    assert client.get("/api/whatsapp/messages", headers=hdr).status_code == 403
    assert _edit(client, hdr).status_code == 403
    assert client.post("/api/whatsapp/messages/payment_paid/discard", headers=hdr).status_code == 403
    assert client.put("/api/whatsapp/messages/manual/deeplink_msg_payment", headers=hdr,
                      json={"text": "x"}).status_code == 403


def test_needs_plan_and_connection(app, client, meta):
    hdr = make_tenant(client, "Biz ed_free", "ed_free")
    data = client.get("/api/whatsapp/messages", headers=hdr).get_json()
    assert data["can_edit"] is False and data["blocked_reason"] and data["mode"] == "deeplink"
    assert _edit(client, hdr).status_code == 402
    assert meta.templates == {}


# ---- tenants who never open the editor ----------------------------------------------

def test_untouched_own_templates_send_exactly_as_before(app, client, meta):
    hdr, tid = _tenant(client, "ed_keep", language="ar", template_subscription_created="new_sub")
    body = "تم تسجيل اشتراك جديد. الإسم: {{1}} في خدمة {{2}}، تنتهي بتاريخ {{3}}، الرصيد $ {{4}} شكراً"
    meta.add("WABA", "new_sub", body, language="ar")
    client.post("/api/whatsapp/templates/sync", headers=hdr)
    _send(tid, "subscription_created", {"plan_name": "Gold", "expiry_date": "2026-12-01", "balance": 5})
    assert _sent_text(meta) == "تم تسجيل اشتراك جديد. الإسم: Ali في خدمة Gold، تنتهي بتاريخ 2026-12-01، الرصيد $ 5.00 شكراً"
    assert _settings(tid).template_subscription_created == "new_sub"


# ---- sync details -----------------------------------------------------------------------

def test_sync_reads_every_page_and_survives_unknown_fields(app, client, monkeypatch):
    hdr, tid = _tenant(client, "ed_pages")
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        if "fields=" in url:
            return Resp({"error": {"message": "Tried accessing nonexisting field"}}, 400)
        page = 2 if "after=C1" in url else 1
        body = {"data": [{"id": str(page), "name": "t%d" % page, "language": "en", "category": "UTILITY",
                          "status": "APPROVED", "components": []}], "paging": {"cursors": {"after": "C%d" % page}}}
        if page == 1:
            body["paging"]["next"] = "https://graph.facebook.com/next"
        return Resp(body)
    monkeypatch.setattr(appmod.requests, "get", fake_get)
    r = client.post("/api/whatsapp/templates/sync", headers=hdr)
    assert r.status_code == 200 and {t["name"] for t in r.get_json()["templates"]} == {"t1", "t2"}
    assert len(calls) == 3


def test_check_pending_survives_one_failing_tenant(app, client, meta, monkeypatch):
    hdr_a, tid_a = _tenant(client, "ed_fail_a", waba="WA")
    hdr_b, tid_b = _tenant(client, "ed_fail_b", waba="WB")
    _edit(client, hdr_a)
    name = _edit(client, hdr_b).get_json()["message"]["pending"]["name"]
    meta.templates[("WB", name, "en")]["status"] = "APPROVED"
    real = meta.get
    monkeypatch.setattr(appmod.requests, "get", lambda url, **k: (_ for _ in ()).throw(OSError("down"))
                        if "/WA/" in url else real(url, **k))
    wa_messages.check_pending(appmod)
    assert _settings(tid_b).template_payment_paid == name


# ---- texts sent by hand ---------------------------------------------------------------------

def test_manual_texts(app, client, meta):
    hdr = make_tenant(client, "Biz ed_man", "ed_man")
    url = "/api/whatsapp/messages/manual/deeplink_msg_payment"
    text = "مرحبا {customer_name}، وصلتنا دفعتك ${amount}."
    assert client.put(url, headers=hdr, json={"text": text}).get_json()["message"]["text"] == text
    assert client.get("/api/whatsapp-settings/deeplink", headers=hdr).get_json()["settings"]["deeplink_msg_payment"] == text
    r = client.put(url, headers=hdr, json={"text": "Hi {customer_name}, balance {balance}."})
    assert r.status_code == 400 and "{balance}" in r.get_json()["error"]
    r = client.put("/api/whatsapp/messages/manual/deeplink_msg_payment_link", headers=hdr, json={"text": "Pay now"})
    assert r.status_code == 400 and "{pay_url}" in r.get_json()["error"]
    assert client.put("/api/whatsapp/messages/manual/access_token", headers=hdr, json={"text": "x"}).status_code == 404
    for field, entry in wst.MANUAL_MESSAGES.items():
        assert wst.validate_manual(field, entry["default"]) == []
        assert getattr(appmod.WhatsAppSettings, field).default.arg == entry["default"]


def test_hand_sent_texts_get_customer_and_business_details(app, client, meta):
    hdr, tid = _tenant(client, "ed_hand")
    _business(tid, business_name="DeltaNet", mobile="01 222 333")
    text = "Hi {customer_name}, {plan} at {plan_price}. Call {business_name} on {business_phone}."
    r = client.put("/api/whatsapp/messages/manual/deeplink_msg_payment", headers=hdr, json={"text": text})
    assert r.status_code == 200 and r.get_json()["message"]["text"] == text
    got = client.get("/api/whatsapp-settings/deeplink", headers=hdr).get_json()["settings"]["deeplink_msg_payment"]
    assert got == "Hi {customer_name}, {plan} at {plan_price}. Call DeltaNet on 01 222 333."
    cust = _customer(tid)
    appmod.db.session.add(appmod.Payment(tenant_id=tid, customer_id=cust.id, amount=25, date=appmod.datetime.utcnow()))
    appmod.db.session.commit()
    rows = [client.get("/api/customers", headers=hdr).get_json()["customers"][0],
            client.get("/api/payments", headers=hdr).get_json()["payments"][0]]
    browser_fills = {"customer_name", "amount", "balance", "expiry_date", "pay_url", "bill_amount"}
    for fields in (row["message_fields"] for row in rows):
        assert fields["plan"] == "Gold" and fields["plan_price"] == "$25.00"
        for field in wst.MANUAL_MESSAGES:
            keys = {k for k, _ in wst.manual_variables(field)} - set(wst.BUSINESS_VARIABLES)
            assert keys <= browser_fills | set(fields)


# ---- migration ------------------------------------------------------------------------------

def test_migration_up_and_down_keeps_existing_rows(tmp_path):
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "migrations", "versions", "a9d4c17e52b8_wa_message_editor.py")
    spec = importlib.util.spec_from_file_location("wa_message_editor_migration", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'm.db').as_posix()}")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE whats_app_settings (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("CREATE TABLE whats_app_template (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO whats_app_settings VALUES (1)")
        conn.exec_driver_sql("INSERT INTO whats_app_template VALUES (1)")
        ctx = MigrationContext.configure(conn, opts={"render_as_batch": True})
        with Operations.context(ctx):
            mod.upgrade()
            mod.upgrade()                                   # safe to repeat
        assert conn.exec_driver_sql("SELECT activate_when_approved FROM whats_app_template").scalar() == 0
        assert conn.exec_driver_sql("SELECT template_reseller_credit_added FROM whats_app_settings").scalar() is None
        with Operations.context(ctx):
            mod.downgrade()
        for table in ("whats_app_settings", "whats_app_template"):
            assert [c["name"] for c in sa.inspect(conn).get_columns(table)] == ["id"]
