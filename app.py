import os

# Gunicorn's gevent worker (see Dockerfile) monkey-patches the stdlib socket/ssl/
# threading modules so `requests` and `websocket-client` calls yield cooperatively,
# but psycopg2 talks to libpq through its own C-level sockets that patch misses
# entirely. Without this, every DB query blocks the whole single-process event
# loop -- freezing all other in-flight greenlets (other requests, WhatsApp AI
# replies) for the query's full duration. This must run before any psycopg2
# connection is opened, so it happens before any other import below.
try:
    import gevent
    from gevent.pool import Pool as _GeventPool
    from psycogreen.gevent import patch_psycopg
    patch_psycopg()
    # Bounds how many WhatsApp CS-AI-reply greenlets can run at once, so a burst
    # of inbound messages (e.g. many customers texting during a real outage)
    # can't open unbounded concurrent DB connections / ElevenLabs sessions.
    AI_REPLY_GREENLET_POOL = _GeventPool(20)
except ImportError:
    gevent = None
    AI_REPLY_GREENLET_POOL = None

import re
import contextlib
import difflib
import modules
import hmac
import hashlib
import math
import time
import threading
import uuid
import secrets
import requests
import traceback
from types import SimpleNamespace
from flask import Flask, jsonify, request, redirect, g, has_request_context, make_response, Response
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from flask_sqlalchemy import SQLAlchemy
from flask_cors import CORS
from datetime import datetime, timedelta, timezone
from sqlalchemy import and_, or_, func, extract
from werkzeug.utils import secure_filename
import atexit
import click
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from flask import send_from_directory
from sqlalchemy.exc import IntegrityError
from dateutil.relativedelta import relativedelta # REQUIRED: pip install python-dateutil
import signal
import sys
import csv
import io
import json
import cs_agent_tools
import functools
import whatsapp_inbox
import wa_campaigns
import wa_connect
import wa_messages
import wa_standard_templates
from flask_bcrypt import Bcrypt
from flask_jwt_extended import create_access_token, get_jwt_identity, jwt_required, JWTManager, verify_jwt_in_request
try:
    from flask_jwt_extended import get_jwt
except ImportError:
    from flask_jwt_extended import get_raw_jwt as get_jwt
from functools import wraps
import calendar
from pywebpush import webpush, WebPusher
import logging
from datetime import timedelta

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s: %(message)s [in %(pathname)s:%(lineno)d]')

basedir = os.path.abspath(os.path.dirname(__file__))

# Load VAPID keys
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY')
VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY')
if not VAPID_PRIVATE_KEY or not VAPID_PUBLIC_KEY:
    try:
        with open(os.path.join(basedir, 'vapid_keys.env'), 'r') as f:
            for line in f:
                if line.startswith('VAPID_PRIVATE_KEY='):
                    VAPID_PRIVATE_KEY = line.split('=', 1)[1].strip()
                elif line.startswith('VAPID_PUBLIC_KEY='):
                    VAPID_PUBLIC_KEY = line.split('=', 1)[1].strip()
    except Exception as e:
        print("Warning: Could not load VAPID keys.", e)

VAPID_CLAIM_EMAIL = os.environ.get('VAPID_CLAIM_EMAIL', 'admin@example.com')

# static_url_path is a parked prefix (NOT '/') so Flask's built-in static handler
# doesn't shadow client-side routes like /login. The serve() catch-all below serves
# build/ files and falls back to index.html for SPA routes (fixes 404 on refresh).
app = Flask(__name__, static_folder='build', static_url_path='/_assets')

from config import Config
app.config.from_object(Config)
_trust_proxy = os.environ.get("TRUST_PROXY", "")
if _trust_proxy.isdigit() and int(_trust_proxy) > 0:
    # TRUST_PROXY=N: N reverse proxies append to X-Forwarded-For in front of us, so
    # rate limits key on the real client IP. Render is 1 hop; Cloudflare Tunnel
    # behind Coolify's Traefik is 2 (the edge adds the client, Traefik adds cloudflared).
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=int(_trust_proxy), x_proto=1)
CORS(app, resources={
    r"/api/*": {"origins": Config.CORS_ORIGINS},
    # MCP connector: AI clients (including browser-based ones like MCP
    # Inspector) call discovery, registration, token and /mcp cross-origin.
    # Bearer tokens only, never cookies, so a wildcard origin is safe here.
    r"/.well-known/oauth-*": {"origins": "*", "send_wildcard": True},
    r"/oauth/*": {"origins": "*", "send_wildcard": True},
    r"/mcp": {"origins": "*", "send_wildcard": True,
              "expose_headers": ["WWW-Authenticate"]},
})

# Error tracking (Phase 2). Dormant/no-op if SENTRY_DSN is unset -- same optional-
# feature pattern as Stripe/FERNET_KEY elsewhere in this file. Import is inside the
# `if` so a dev environment without the package installed doesn't need it either.
if Config.SENTRY_DSN:
    import sentry_sdk
    from sentry_sdk.integrations.flask import FlaskIntegration
    sentry_sdk.init(
        dsn=Config.SENTRY_DSN,
        environment=Config.SENTRY_ENVIRONMENT,
        integrations=[FlaskIntegration()],
        traces_sample_rate=0.0,  # error tracking only for now, no perf tracing spend
        send_default_pii=False,  # this app handles tenant billing/PII -- opt-in only
    )

# Served from frontend/public/serviceBillsLogo.png (build/ in prod). Used whenever
# a tenant hasn't uploaded their own logo via /api/business-settings.
DEFAULT_LOGO_URL = '/serviceBillsLogo.png'
DEFAULT_TIMEZONE = 'Asia/Beirut'

from sqlalchemy import MetaData
# Explicit naming convention so Alembic can add/drop constraints by name across
# engines (needed for the Postgres FK/unique reconciliation in Phase 3).
_naming_convention = MetaData(naming_convention={
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
})
db = SQLAlchemy(app, metadata=_naming_convention)
from flask_migrate import Migrate
# render_as_batch=True lets Alembic emit SQLite-safe table rebuilds for ALTERs.
migrate = Migrate(app, db, render_as_batch=True)
bcrypt = Bcrypt(app)
jwt = JWTManager(app)

from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

# Shared rate-limiting infrastructure -- see
# docs/superpowers/plans/2026-08-27-tenant-whish-customer-payments.md, Task 1
# (Resolved product decision #8 in the sibling spec). In-memory storage
# (single-gunicorn-worker deployment per render.yaml/Dockerfile today). No
# default_limits: existing authenticated routes are unaffected by this --
# only routes that opt in with @limiter.limit(...) are throttled.
limiter = Limiter(key_func=get_remote_address, app=app, storage_uri="memory://", default_limits=[])

# Multi-tenancy scoping helpers (Phase 2). tenancy.py imports `db` lazily inside
# functions, so importing it here does not create a circular import.
from tenancy import (
    current_tenant_id, current_tenant, tenant_query, new_for_tenant, get_tenant_settings,
    tenant_required, superadmin_required, require_module,
)
from crypto import EncryptedString
import storage
import email_util
import mikrotik
import vsol_olt
import upstream_portal
import upstream_portal_krypton
import upstream_costs
import fx
from itsdangerous import URLSafeTimedSerializer, BadData


def _make_signed_token(salt, value):
    return URLSafeTimedSerializer(app.config["JWT_SECRET_KEY"], salt=salt).dumps(value)


def _read_signed_token(salt, token, max_age):
    """Return the payload, or None if the token is invalid/expired."""
    try:
        return URLSafeTimedSerializer(app.config["JWT_SECRET_KEY"], salt=salt).loads(token, max_age=max_age)
    except BadData:
        return None
from werkzeug.exceptions import Unauthorized


@app.errorhandler(Unauthorized)
def _unauthorized(e):
    return jsonify(msg=getattr(e, "description", "Unauthorized")), 401


# Phase 2: a real liveness/readiness check, replacing a static-file check that
# proved nothing about the app itself. Unauthenticated by design (load balancers/
# uptime monitors don't carry a JWT); reveals no tenant data, only DB reachability.
@app.route('/health')
@app.route('/api/health')
def health_check():
    db_ok = True
    db_error = None
    try:
        db.session.execute(db.text('SELECT 1'))
    except Exception as e:
        db_ok = False
        db_error = str(e)

    payload = {
        'status': 'ok' if db_ok else 'unhealthy',
        'database': 'ok' if db_ok else 'error',
    }
    if db_error:
        payload['database_error'] = db_error
    return jsonify(payload), 200 if db_ok else 503


# Database Models (unchanged)
class OnpremLicense(db.Model):
    __tablename__ = "onprem_license"
    id = db.Column(db.String(36), primary_key=True)            # uuid4 = license_id
    license_key = db.Column(db.String(24), unique=True, nullable=False, index=True)  # SB-XXXX-XXXX-XXXX
    business_name = db.Column(db.String(200), nullable=False)
    owner_phone = db.Column(db.String(40), nullable=True)
    machine_id = db.Column(db.String(128), nullable=True, index=True)
    trial = db.Column(db.Boolean, nullable=False, default=False)
    base_term = db.Column(db.String(16), nullable=False)       # monthly|yearly|lifetime|trial
    base_expires_at = db.Column(db.String(10), nullable=False)  # ISO date
    modules = db.Column(db.JSON, nullable=True)                 # {key: {term, expires_at}}
    revoked = db.Column(db.Boolean, nullable=False, default=False)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    activated_at = db.Column(db.DateTime, nullable=True)
    last_refresh_at = db.Column(db.DateTime, nullable=True)
    last_app_version = db.Column(db.String(40), nullable=True)


class Release(db.Model):
    """SaaS only: published ServiceBills on-prem releases (served by /api/updates/latest)."""
    __tablename__ = "release"
    id = db.Column(db.Integer, primary_key=True)
    version = db.Column(db.String(20), unique=True, nullable=False)   # MAJOR.MINOR.PATCH
    release_date = db.Column(db.String(10), nullable=False)           # ISO date
    notes = db.Column(db.Text, nullable=True)
    min_upgrade_from = db.Column(db.String(20), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class InstalledLicense(db.Model):
    """On-prem only: the single (id=1) installed license row."""
    __tablename__ = "installed_license"
    id = db.Column(db.Integer, primary_key=True)
    license_text = db.Column(db.Text, nullable=True)
    revoked = db.Column(db.Boolean, nullable=False, default=False)
    last_seen_at = db.Column(db.DateTime, nullable=True)
    last_refresh_at = db.Column(db.DateTime, nullable=True)
    last_refresh_error = db.Column(db.String(500), nullable=True)
    revision = db.Column(db.Integer, nullable=False, default=0, server_default='0')


class Tenant(db.Model):
    __tablename__ = "tenant"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    slug = db.Column(db.String(80), unique=True, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="active")  # active, suspended
    plan = db.Column(db.String(20), nullable=False, default="free")      # free, pro, ...
    stripe_customer_id = db.Column(db.String(120), nullable=True)
    stripe_subscription_id = db.Column(db.String(120), nullable=True)
    # Self-serve Pro via Whish (see docs/superpowers/specs/2026-08-26-whish-self-serve-billing-design.md):
    # null for Free; the paid-through timestamp for Pro. Whish has no
    # recurring-billing concept, so this is advanced manually on each
    # successful checkout, not by any webhook/subscription-lifecycle event.
    plan_expires_at = db.Column(db.DateTime, nullable=True)
    # Set once the pre-expiry reminder email has gone out, so the daily
    # scheduler job sends it once per expiry cycle, not once per tick.
    plan_expiry_reminder_sent_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # The tenant-wide self-service Whish payment page's URL slug (2026-08-27
    # plan amendment) -- null until staff first generate it (Task 20).
    public_pay_slug = db.Column(db.String(32), nullable=True, unique=True, index=True)
    # Super-admin per-tenant module overrides on top of the plan bundle,
    # e.g. {"network": true, "ai_cs": false}. NULL = none. See modules.py.
    module_overrides = db.Column(db.JSON, nullable=True)
    # Mobile number given at signup, so the platform operator can reach the
    # tenant (shown on the super-admin page). Null for tenants that predate it.
    contact_phone = db.Column(db.String(30), nullable=True)

    def to_dict(self):
        return {"id": self.id, "name": self.name, "slug": self.slug,
                "modules": sorted(modules.enabled_for(self)),
                "status": self.status, "plan": self.plan,
                # ISO-8601 with an explicit UTC 'Z' marker -- naive '%Y-%m-%d %H:%M:%S'
                # was silently parsed as browser-LOCAL time by `new Date(...)` on the
                # frontend, skewing the expiry countdown by the viewer's UTC offset.
                "plan_expires_at": self.plan_expires_at.strftime('%Y-%m-%dT%H:%M:%SZ') if self.plan_expires_at else None}


class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(128), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='user') # Roles: 'user', 'admin', 'superadmin'
    # NULL tenant_id denotes a platform super-admin who operates servicesBills itself.
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=True, index=True)
    email = db.Column(db.String(200), unique=True, nullable=True)
    email_verified = db.Column(db.Boolean, nullable=False, default=False)

    def set_password(self, password):
        self.password_hash = bcrypt.generate_password_hash(password).decode('utf8')

    def check_password(self, password):
        return bcrypt.check_password_hash(self.password_hash, password)

class Reseller(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(20), nullable=False)
    type = db.Column(db.String(20), nullable=False) # 'type1' or 'type2'
    balance = db.Column(db.Numeric(18, 4, asdecimal=False), default=0.0)
    customers = db.relationship('Customer', backref='reseller', lazy=True)
    payments = db.relationship('ResellerPayment', backref='reseller', lazy=True, cascade="all, delete-orphan")

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'phone': self.phone,
            'type': self.type,
            'balance': float(self.balance)
        }

class ResellerPayment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    reseller_id = db.Column(db.Integer, db.ForeignKey('reseller.id'), nullable=False)
    # Set for per-customer billing entries (credit_added charges); null for reseller-level
    # entries not tied to one customer (manual add_credit/apply_discount/collect_payment).
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=True, index=True)
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    type = db.Column(db.String(50), nullable=False) # 'credit_added', 'payment_received', 'discount_applied'
    date = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    description = db.Column(db.String(200))
    # How the money moved: None/'cash' or 'whish' (the business's Whish account).
    # Splits the Daily Cash flow into its cash and Whish columns.
    paid_via = db.Column(db.String(10), nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'reseller_id': self.reseller_id,
            'customer_id': self.customer_id,
            'amount': float(self.amount),
            'type': self.type,
            'date': self.date.strftime('%Y-%m-%d %H:%M:%S'),
            # Reseller-level entries (no customer: add_credit/apply_discount/
            # collect_payment) are stamped with utcnow; customer billing
            # entries carry the cycle's calendar date instead.
            'date_is_utc': self.customer_id is None,
            'description': self.description,
            'paid_via': self.paid_via or 'cash'
        }

class UpstreamProvider(db.Model):
    """A third-party upstream RADIUS operator the tenant is a subreseller of
    (mode: 'upstream_bridge'). Money direction is the mirror of Reseller: the
    tenant owes this provider, not the other way around."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    product = db.Column(db.String(20), nullable=False, default='manual')  # 'proradius', 'radiusnew', 'krypton', 'manual'
    portal_url = db.Column(db.String(300), nullable=True)
    portal_username = db.Column(db.String(100), nullable=True)
    portal_password = db.Column(EncryptedString, nullable=True)  # encrypted at rest; unused until portal automation ships
    balance = db.Column(db.Numeric(18, 4, asdecimal=False), default=0.0)
    status = db.Column(db.String(20), default='active')
    customers = db.relationship('Customer', backref='upstream_provider', lazy=True)
    payments = db.relationship('UpstreamProviderPayment', backref='upstream_provider', lazy=True, cascade="all, delete-orphan")

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'product': self.product,
            'portal_url': self.portal_url or '',
            'portal_username': self.portal_username or '',
            'balance': float(self.balance),
            'status': self.status
        }

class UpstreamProviderPayment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    upstream_provider_id = db.Column(db.Integer, db.ForeignKey('upstream_provider.id'), nullable=False)
    # Set for a specific customer's renewal cost; null for provider-level manual top-ups.
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=True, index=True)
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    type = db.Column(db.String(50), nullable=False)  # 'balance_topup', 'renewal_cost', 'manual_adjustment'
    date = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    description = db.Column(db.String(200))
    # How the money moved: None/'cash' or 'whish' (the business's Whish account).
    # Splits the Daily Cash flow into its cash and Whish columns.
    paid_via = db.Column(db.String(10), nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'upstream_provider_id': self.upstream_provider_id,
            'customer_id': self.customer_id,
            'amount': float(self.amount),
            'type': self.type,
            'date': self.date.strftime('%Y-%m-%d %H:%M:%S'),
            'description': self.description,
            'paid_via': self.paid_via or 'cash'
        }

class UpstreamRead(db.Model):
    """The last read of one upstream portal's whole subscriber list (one row per
    provider). The subscribers themselves are UpstreamSubscriber rows, replaced
    together on every good read; a failed read only sets status/last_error and
    leaves the last good one in place. Written only by upstream_costs.py."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    upstream_provider_id = db.Column(db.Integer, db.ForeignKey('upstream_provider.id'), nullable=False, unique=True)
    status = db.Column(db.String(10), nullable=False, default='never')  # never | running | ok | failed
    started_at = db.Column(db.DateTime, nullable=True)
    read_at = db.Column(db.DateTime, nullable=True)  # last GOOD read
    last_error = db.Column(db.String(30), nullable=True)  # reason code of the last attempt, if it failed
    complete = db.Column(db.Boolean, nullable=False, default=False)  # the list was read to its end
    headers = db.Column(db.JSON, nullable=True)  # the page's column headings, for the owner to pick from
    prices = db.Column(db.JSON, nullable=True)  # {plan: [amount, currency]} from the portal's own plan list
    # Headings the owner picked. NULL = find them automatically.
    plan_column = db.Column(db.String(100), nullable=True)
    cost_column = db.Column(db.String(100), nullable=True)
    # Headings the last good read really used.
    plan_column_used = db.Column(db.String(100), nullable=True)
    cost_column_used = db.Column(db.String(100), nullable=True)


class UpstreamSubscriber(db.Model):
    """One subscriber as the upstream portal listed it on the last good read.
    No name, phone or address is kept -- only what the cost summary needs."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    upstream_provider_id = db.Column(db.Integer, db.ForeignKey('upstream_provider.id'), nullable=False)
    username = db.Column(db.String(150), nullable=False)
    plan_name = db.Column(db.String(200), nullable=True)
    status = db.Column(db.String(20), nullable=True)
    expiry = db.Column(db.DateTime, nullable=True)  # as the portal shows it, in the portal's own local time
    cost = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=True)
    currency = db.Column(db.String(3), nullable=True)  # NULL = the portal shows a bare number

    __table_args__ = (
        db.UniqueConstraint('upstream_provider_id', 'username', name='uq_upstream_subscriber'),
    )


class UpstreamPlanLink(db.Model):
    """Which of an upstream's own plans a ServiceBills plan is sold on there."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    upstream_provider_id = db.Column(db.Integer, db.ForeignKey('upstream_provider.id'), nullable=False)
    subscription_plan_id = db.Column(db.Integer, db.ForeignKey('subscription_plan.id'), nullable=False, index=True)
    upstream_plan_name = db.Column(db.String(200), nullable=False)

    __table_args__ = (
        db.UniqueConstraint('upstream_provider_id', 'subscription_plan_id', name='uq_upstream_plan_link'),
    )


class NetworkDevice(db.Model):
    """A network device the tenant owns: the single row for one physical box,
    covering both RouterOS-level health (reachability, uptime, interface
    status) and, for a router running a local PPPoE server, the customers
    authenticating against it. A tenant's CCR can run in bridge mode (no local
    PPPoE) and still be worth monitoring here. Health checks are on-demand
    only: no scheduled job, no history -- see
    docs/superpowers/specs/2026-09-01-network-device-health-monitoring-design.md
    and docs/superpowers/specs/2026-09-07-mikrotik-device-consolidation-design.md."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    host = db.Column(db.String(255), nullable=False)
    api_port = db.Column(db.Integer, nullable=False, default=8728)
    use_tls = db.Column(db.Boolean, nullable=False, default=False)
    # Only needed when this router runs more than one PPPoE server instance
    # (DeltaNet's CCR runs four: BCH enabled, BCHVPN/MYISP/SMN-W disabled), or
    # when its network is shared with another ISP. Blank means "match by
    # /ppp/secret name only", which is correct for a single-instance router --
    # see mikrotik._secret_where().
    service_name = db.Column(db.String(100), nullable=True)
    username = db.Column(db.String(100), nullable=False)
    password = db.Column(EncryptedString, nullable=False)  # encrypted at rest
    status = db.Column(db.String(20), default='active')
    # Set opportunistically by the most recent "Check Now" click -- there is
    # no standalone scheduled health-check job in this scope.
    last_checked_at = db.Column(db.DateTime, nullable=True)
    last_status = db.Column(db.String(20), nullable=True)  # 'online', 'unreachable', 'auth_failed'
    # Raw RouterOS interface name -> staff-assigned friendly label, e.g.
    # {"ether1": "thglobal", "sfp1": "smart networks"}. Populated by staff
    # after a first Check Now reveals the device's real interface names --
    # nobody has confirmed the exact interface-to-upstream mapping in advance.
    interface_labels = db.Column(db.JSON, nullable=False, default=dict)
    # Offline-alert state -- see _evaluate_device_alert and
    # docs/superpowers/specs/2026-10-14-network-offline-alerts-design.md.
    # alert_status is what staff were last TOLD ('online' | 'down' | None =
    # never told anything), which is deliberately separate from last_status
    # (what the last check saw): one failed walk changes last_status, but only
    # a confirmed outage changes alert_status. failing_since is when the
    # current run of non-online results began. onu_alert_state holds the PON
    # ports with an active mass-drop alert: {pon_port: {'macs': [...], 'at': iso}}.
    alert_status = db.Column(db.String(10), nullable=True)
    failing_since = db.Column(db.DateTime, nullable=True)
    onu_alert_state = db.Column(db.JSON, nullable=True)
    # Which connector module handles this row: mikrotik.py for 'mikrotik_ccr',
    # vsol_olt.py for 'vsol_olt'. A string discriminator, mirroring the existing
    # UpstreamProvider.product convention rather than an enum table. The default
    # exists to backfill the one pre-existing row (DeltaNet's CCR) during the
    # migration -- the create endpoint requires callers to state it explicitly.
    device_type = db.Column(db.String(20), nullable=False, default='mikrotik_ccr',
                            server_default='mikrotik_ccr')
    # Self-referential: the CCR is the root (null parent); the OLT's parent is
    # the CCR. This is what turns the flat device list into the Network Tree.
    parent_device_id = db.Column(db.Integer, db.ForeignKey('network_device.id'), nullable=True)
    children = db.relationship(
        'NetworkDevice', backref=db.backref('parent', remote_side=[id]),
        lazy='select',
    )
    customers = db.relationship('Customer', backref='network_device', lazy=True)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'host': self.host,
            'api_port': self.api_port,
            'use_tls': self.use_tls,
            'service_name': self.service_name,
            'device_type': self.device_type,
            'parent_device_id': self.parent_device_id,
            'username': self.username,
            'status': self.status,
            'last_checked_at': self.last_checked_at.strftime('%Y-%m-%d %H:%M:%S') if self.last_checked_at else None,
            'last_status': self.last_status,
            'interface_labels': self.interface_labels or {},
        }

NODE_KINDS = ('root', 'junction', 'onu')


class NetworkNode(db.Model):
    """One point on the geographic fibre map. Each node's link to its parent
    IS a span -- fibre is a tree, so a node has exactly one parent and no
    separate span table is needed. Mirrors NetworkDevice.parent_device_id.

    See docs/superpowers/specs/2026-09-10-network-geo-fiber-map-design.md."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    olt_device_id = db.Column(db.Integer, db.ForeignKey('network_device.id'), nullable=False)
    kind = db.Column(db.String(10), nullable=False)          # one of NODE_KINDS
    label = db.Column(db.String(100), nullable=False)
    # Numeric, not Float: ~11cm of precision with no binary-float drift across
    # the JSON round-trip a drag-to-reposition performs on every save.
    latitude = db.Column(db.Numeric(9, 6), nullable=False)
    longitude = db.Column(db.Numeric(9, 6), nullable=False)
    parent_node_id = db.Column(db.Integer, db.ForeignKey('network_node.id'), nullable=True)
    # Colon-form MAC (see _canonical_mac). Set only when kind == 'onu'; this is
    # what binds a placed point to a live ONU in the OLT's walk. Bound by MAC
    # rather than (pon, onu_id) because a MAC survives the ONU being moved
    # between PON ports, and it is the key Customer.onu_mac_address uses.
    onu_mac = db.Column(db.String(20), nullable=True, index=True)
    # Volatile scraped state, overwritten each fetch, never appended to.
    # DISPLAY ONLY -- _compute_map_status must not read these. Populated by a
    # later plan; the columns exist now so the map's one migration is the only
    # one this feature needs.
    last_dereg_reason = db.Column(db.String(20), nullable=True)
    # When WE read it, deliberately not the OLT's own timestamp: the OLT has no
    # real clock and reports uptime-relative times like 1970/01/30 17:52:34.
    last_dereg_reason_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'olt_device_id': self.olt_device_id,
            'kind': self.kind,
            'label': self.label,
            # float(), not str(): Numeric round-trips as Decimal, which is not
            # JSON-serialisable and would 500 the whole map endpoint.
            'latitude': float(self.latitude),
            'longitude': float(self.longitude),
            'parent_node_id': self.parent_node_id,
            'onu_mac': self.onu_mac,
            'last_dereg_reason': self.last_dereg_reason,
        }

# What the agent will relay. Six reads, plus two PPPoE writes added in the
# writes cycle -- see docs/superpowers/specs/2026-09-08-relay-pppoe-writes-design.md.
# The writes are capped on the agent's own side (max_suspends_per_hour in
# agent.toml), because relaying them hands the cloud a disconnect primitive it
# deliberately did not have. Suspends are capped; unsuspends are not.
AGENT_OPERATIONS = (
    'test_connection', 'device_health', 'secret_status',
    'active_session', 'olt_status', 'cpe_locations',
    'suspend_secret', 'unsuspend_secret',
)

# Which operations each kind of device can actually answer. NETWORK_DEVICE_TYPES
# is a closed set of exactly two, so this mapping is total and there is no
# fallback branch to get wrong. Together the two rows cover AGENT_OPERATIONS
# exactly -- a test asserts that, so adding an operation without placing it here
# fails loudly rather than becoming quietly unreachable.
DEVICE_TYPE_OPERATIONS = {
    'vsol_olt': ('olt_status', 'cpe_locations'),
    'mikrotik_ccr': ('device_health', 'test_connection',
                     'secret_status', 'active_session',
                     'suspend_secret', 'unsuspend_secret'),
}

# An agent older than this cannot perform a write at all -- its
# ALLOWED_OPERATIONS predates suspend_secret/unsuspend_secret, so it would
# refuse the job. Checking here means the user is told to update their agent,
# instead of clicking Suspend and waiting for a refusal from the box.
MIN_AGENT_VERSION_FOR_WRITES = (1, 3, 0)


def _parse_agent_version(raw):
    """'1.3.0' -> (1, 3, 0). None for anything this cannot read confidently.

    Deliberately strict: exactly three integer parts, nothing else. An agent
    whose version we cannot parse is treated as too old rather than given the
    benefit of the doubt, because the failure mode of guessing wrong is a
    queued job that will be refused on the box with no explanation.
    """
    parts = (raw or '').strip().split('.')
    if len(parts) != 3:
        return None
    try:
        return tuple(int(part) for part in parts)
    except ValueError:
        return None


def _agent_can_write(agent):
    """(True, None) if this agent can perform a relayed write, else
    (False, message). Accepts None for 'no agent registered'."""
    version = _parse_agent_version(getattr(agent, 'agent_version', None)) if agent else None
    if version is None or version < MIN_AGENT_VERSION_FOR_WRITES:
        return False, (
            'Update your on-prem agent to {} or newer to use this action. '
            'Copy the current agent files onto your agent machine and '
            'restart it, then try again.'.format(
                '.'.join(str(part) for part in MIN_AGENT_VERSION_FOR_WRITES)))
    return True, None

# An agent that hasn't polled within this window is treated as offline, and
# jobs are refused rather than queued for something that will never run them.
AGENT_ONLINE_WINDOW_SECONDS = 30

# --- Connector fingerprints -------------------------------------------------
#
# The agent runs three source files copied by hand onto a box on the tenant's
# LAN: agent/servicebills_agent.py and the two connectors beside it. Only the
# first of those carries AGENT_VERSION, so an owner who copies the agent script
# but forgets a connector sees a freshly bumped version number in Settings
# beside a connector from three deploys ago -- and the symptom is not an error,
# it is a feature quietly returning nothing. That happened twice in one day
# with a stale vsol_olt.py.
#
# So the agent reports a short content hash per file (see its
# compute_connector_fingerprint) and this server hashes its own copies the same
# way. A mismatch names the specific file, because "something is stale" would
# not have shortened either of those debugging rounds -- "vsol_olt.py is stale"
# would have ended them.
#
# Self-reported, and therefore not a security control. It does not need to be:
# an agent that wanted to lie about this already holds every device credential
# in agent.toml.

# Must stay equal to the agent's FINGERPRINT_LENGTH, or nothing ever matches.
AGENT_FINGERPRINT_LENGTH = 12

# Bounds what gets stored from an untrusted header. Three names at twelve hex
# characters is ~62 characters; the rest is headroom for a file added later.
MAX_CONNECTOR_FINGERPRINT_LENGTH = 200


def _file_fingerprint(path):
    """A short content hash of one source file, or None if it can't be read.

    Line endings are normalised first, exactly as the agent does it: these
    files reach the on-prem box by hand -- a git checkout with core.autocrlf, a
    zip, an editor that rewrites newlines -- so a CRLF/LF difference is a
    transport artefact rather than a stale file. Skipping this would report
    every correctly-updated Windows box as stale, which is worse than having
    no check at all.
    """
    try:
        with open(path, 'rb') as handle:
            data = handle.read()
    except OSError:
        return None
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(data).hexdigest()[:AGENT_FINGERPRINT_LENGTH]


_expected_connector_fingerprints_cache = None


def _expected_connector_fingerprints():
    """The agent-side source files as THIS deploy ships them, by short name.

    Computed once and cached: the files cannot change under a running process.
    A file that cannot be read is left out of the mapping entirely, and an
    absent name is never compared -- an unreadable file on this side must not
    make every agent look stale.
    """
    global _expected_connector_fingerprints_cache
    if _expected_connector_fingerprints_cache is None:
        here = os.path.dirname(os.path.abspath(__file__))
        sources = {
            'agent': os.path.join(here, 'agent', 'servicebills_agent.py'),
            # Resolved through the imported modules, the same way the agent
            # resolves them, so both sides hash the file actually in use.
            'mikrotik': getattr(mikrotik, '__file__', '') or '',
            'vsol_olt': getattr(vsol_olt, '__file__', '') or '',
        }
        computed = {}
        for name, path in sources.items():
            digest = _file_fingerprint(path)
            if digest:
                computed[name] = digest
        _expected_connector_fingerprints_cache = computed
    return _expected_connector_fingerprints_cache


def _parse_connector_fingerprint(raw):
    """'a=1,b=2' -> {'a': '1', 'b': '2'}. Unparseable pairs are dropped.

    The input is a header from the agent, so it is shape-checked rather than
    trusted: anything without a name and a value on both sides of an '=' is
    not a fingerprint and is skipped.
    """
    parsed = {}
    for chunk in (raw or '').split(','):
        name, separator, digest = chunk.partition('=')
        if separator and name.strip() and digest.strip():
            parsed[name.strip()] = digest.strip()
    return parsed


def _connector_status(reported_raw):
    """(status, stale_names) for whatever an agent last reported.

    status is 'unknown' when there is nothing to compare. An agent predating
    this check sends no header at all, and that is NOT the same as a mismatch:
    telling that owner their files are stale would send them to re-copy files
    they may have copied ten minutes ago, when what actually produces an
    answer is restarting the agent on a build that reports.
    """
    reported = _parse_connector_fingerprint(reported_raw)
    expected = _expected_connector_fingerprints()
    shared = sorted(set(reported) & set(expected))
    if not shared:
        return 'unknown', []
    stale = [name for name in shared if reported[name] != expected[name]]
    return ('stale' if stale else 'current'), stale


class NetworkAgent(db.Model):
    """A relay running on the tenant's own LAN. It polls for jobs outbound, so
    nothing connects inbound to their network. One agent per tenant --
    enforced both by the create route's pre-insert check (for a friendly 400)
    and by this unique constraint (the backstop: two concurrent creates can
    both pass the application check, but only one can insert)."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, unique=True)
    name = db.Column(db.String(100), nullable=False)
    # sha256 hash (hex digest) of the token's secret half only -- not bcrypt.
    # The secret is already a high-entropy random value (see
    # _issue_agent_token's comment for why a slow KDF buys nothing here and
    # costs a lot). The token is shown once at creation and never stored.
    # See _authenticate_agent for the format and the comparison.
    token_hash = db.Column(db.String(255), nullable=False)
    last_seen_at = db.Column(db.DateTime, nullable=True)  # stamped on every poll
    agent_version = db.Column(db.String(20), nullable=True)
    # 'name=hash' pairs the agent reports for the source files it loaded, as
    # sent verbatim in X-Agent-Connectors. Compared against this deploy's own
    # copies so Settings can tell "agent 1.2.0" apart from "agent 1.2.0
    # running a connector from three deploys ago" -- see the block above
    # AGENT_FINGERPRINT_LENGTH for why that distinction earns a column.
    connector_fingerprint = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Set when staff were told this agent (and so the whole site) went
    # offline; cleared, with a "back online" push, once it polls again. See
    # _check_agent_heartbeat_alert.
    offline_alerted_at = db.Column(db.DateTime, nullable=True)

    def is_online(self):
        if not self.last_seen_at:
            return False
        age = (datetime.utcnow() - self.last_seen_at).total_seconds()
        return age <= AGENT_ONLINE_WINDOW_SECONDS

    def to_dict(self):
        # The raw fingerprint string is deliberately not exposed: on its own it
        # is half a comparison, and the half the UI needs is the verdict.
        connectors_status, stale_connectors = _connector_status(self.connector_fingerprint)
        return {
            'id': self.id,
            'name': self.name,
            'last_seen_at': self.last_seen_at.strftime('%Y-%m-%d %H:%M:%S') if self.last_seen_at else None,
            'agent_version': self.agent_version,
            'is_online': self.is_online(),
            'connectors_status': connectors_status,   # 'unknown' | 'current' | 'stale'
            'stale_connectors': stale_connectors,     # short names, e.g. ['vsol_olt']
        }


class NetworkAgentJob(db.Model):
    """One relayed device call. Created by the cloud, claimed and completed by
    the agent, polled by the browser. Expiry is computed lazily on read, not
    by a scheduled job -- there wasn't one to piggyback on when this was
    written (see _expire_job_if_stale's docstring); a real Cron Job could
    replace this now, but nothing has needed it enough to be worth the
    change."""
    __table_args__ = (
        db.Index('ix_network_agent_job_device_op', 'device_id', 'operation', 'status', 'created_at'),
    )
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    device_id = db.Column(db.Integer, db.ForeignKey('network_device.id'), nullable=False)
    operation = db.Column(db.String(30), nullable=False)  # one of AGENT_OPERATIONS
    params = db.Column(db.JSON, nullable=True)   # e.g. {"pppoe_username": "..."}
    status = db.Column(db.String(10), nullable=False, default='pending')
    result = db.Column(db.JSON, nullable=True)   # the connector's success value
    error = db.Column(db.Text, nullable=True)    # the connector's failure message
    requested_by_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    claimed_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'device_id': self.device_id,
            'operation': self.operation,
            'status': self.status,
            'result': self.result,
            'error': self.error,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
            'finished_at': self.finished_at.strftime('%Y-%m-%d %H:%M:%S') if self.finished_at else None,
        }


db.Index('ix_network_agent_job_poll', NetworkAgentJob.tenant_id,
         NetworkAgentJob.status, NetworkAgentJob.created_at)


class NetworkAlertEvent(db.Model):
    """One network alert raised for a tenant (device down/up, agent offline/
    online, ONU mass drop/recovery) -- the record behind every 'network' push,
    kept whether or not the push itself was delivered or suppressed. Pruned
    after NETWORK_ALERT_EVENT_RETENTION_DAYS by the scheduled refresh job."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    # SET NULL: a history row must not block deleting the device it names.
    device_id = db.Column(db.Integer, db.ForeignKey('network_device.id', ondelete='SET NULL'), nullable=True)
    kind = db.Column(db.String(20), nullable=False)  # see NETWORK_ALERT_KINDS
    message = db.Column(db.String(500), nullable=False)
    pushed = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class NetworkWriteAudit(db.Model):
    """One record per PPPoE write ServiceBills performed or asked for.

    Job rows cannot serve as the audit trail: _prune_stale_agent_jobs deletes
    terminal jobs after NETWORK_AGENT_JOB_RETENTION_DAYS, and a disconnect is
    exactly the thing you want to be able to look up months later.

    In agent mode this pairs with a line in the agent's own agent.log, giving
    two records of every relayed write -- one of which an attacker who owns the
    cloud cannot edit. A direct-mode write has only this row, which is correct:
    there the cloud IS the party making the connection, so there is no second
    witness to have.
    """
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    # SET NULL (not the database's default NO ACTION) on all four FKs below:
    # this is an audit trail, not a live reference, so it must outlive the
    # things it points at being deleted -- a pruned job, a churned customer, a
    # decommissioned device, a removed staff account. NO ACTION would instead
    # make Postgres refuse the DELETE outright the moment any audit row points
    # at the thing being deleted, turning routine cleanup into a crash. CASCADE
    # was also considered and rejected: it would delete the audit row along
    # with its subject, which is exactly the durability this table exists to
    # provide against (see the class docstring).
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id', ondelete='SET NULL'), nullable=True)
    network_device_id = db.Column(db.Integer, db.ForeignKey('network_device.id', ondelete='SET NULL'), nullable=True)
    # Recorded as sent, not looked up later: the point of the audit is what was
    # actually acted on, which survives the customer row being edited or
    # deleted -- customer_id's ondelete='SET NULL' above is what makes
    # "deleted" true rather than aspirational.
    pppoe_username = db.Column(db.String(100), nullable=False)
    action = db.Column(db.String(10), nullable=False)   # 'suspend' | 'unsuspend'
    # NULL means the automatic restore after a settling payment -- nobody
    # clicked it -- but ONLY in combination with requested_by_username below
    # also being NULL. On its own this column going NULL is ambiguous:
    # ondelete='SET NULL' fires just as readily when a human DID click it and
    # that person's account was later deleted -- routine staff offboarding via
    # DELETE /api/users/<int:user_id>, not a hypothetical.
    requested_by_user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    # Recorded as sent, not looked up later -- same rationale as
    # pppoe_username above: requested_by_user_id's own ondelete='SET NULL'
    # means the FK can no longer be trusted to still name the acting user once
    # that user's account is deleted. Without this snapshot, "nobody clicked
    # it" (the automatic restore) and "someone did, and their account is
    # gone" both collapse to the same NULL and become indistinguishable.
    requested_by_username = db.Column(db.String(80), nullable=True)
    # Nullable, and actually set to NULL -- not left dangling -- once the job
    # it names is pruned by _prune_stale_agent_jobs: ondelete='SET NULL' is
    # what makes that safe instead of making every prune past that point raise.
    job_id = db.Column(db.Integer, db.ForeignKey('network_agent_job.id', ondelete='SET NULL'), nullable=True)
    outcome = db.Column(db.String(10), nullable=False, default='queued')  # queued|ok|failed
    message = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    def to_dict(self):
        return {
            'id': self.id,
            'customer_id': self.customer_id,
            'pppoe_username': self.pppoe_username,
            'action': self.action,
            'requested_by_user_id': self.requested_by_user_id,
            'requested_by_username': self.requested_by_username,
            'outcome': self.outcome,
            'message': self.message,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
        }


class Customer(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(20), nullable=False)
    address = db.Column(db.String(200), nullable=False)
    sector = db.Column(db.String(100), nullable=True)
    subscription_plan_id = db.Column(db.Integer, db.ForeignKey('subscription_plan.id'), nullable=False)
    subscription_start_date = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    subscription_expiry_date = db.Column(db.DateTime, nullable=False, index=True)
    is_subscription_active = db.Column(db.Boolean, default=True)
    balance = db.Column(db.Numeric(18, 4, asdecimal=False), default=0.0)
    discount = db.Column(db.Numeric(18, 4, asdecimal=False), default=0.0)
    cost_override = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=True)
    reseller_id = db.Column(db.Integer, db.ForeignKey('reseller.id'), nullable=True)
    # Populated only when the tenant's BusinessSettings.network_mode is
    # 'upstream_bridge' -- the upstream RADIUS operator and this customer's
    # login/account name on that operator's portal.
    upstream_provider_id = db.Column(db.Integer, db.ForeignKey('upstream_provider.id'), nullable=True)
    upstream_username = db.Column(db.String(100), nullable=True)
    # Read-only mirror of this customer's real state on the upstream portal,
    # written only by upstream_portal.get_subscriber_status() or
    # upstream_portal_krypton.get_subscriber_status() (dispatched by
    # UpstreamProvider.product) via the /upstream-status-sync endpoint --
    # never by billing logic. A failed sync leaves all three untouched
    # rather than clearing them. See
    # docs/superpowers/specs/2026-08-22-upstream-status-sync-design.md and
    # docs/superpowers/specs/2026-08-23-krypton-upstream-status-sync-design.md.
    upstream_actual_expiry = db.Column(db.DateTime, nullable=True)
    upstream_last_status = db.Column(db.String(20), nullable=True)  # 'online' | 'offline' | 'expired' | 'near_expiry' | 'blocked' | 'quota_exceeded' | 'unknown'
    upstream_last_synced_at = db.Column(db.DateTime, nullable=True)
    # Populated only when network_mode is 'local_mikrotik' -- the router this
    # customer authenticates against and their /ppp/secret name on it.
    network_device_id = db.Column(db.Integer, db.ForeignKey('network_device.id'),
                                  nullable=True, index=True)
    pppoe_username = db.Column(db.String(100), nullable=True)
    # MAC of the ONU serving this customer, as the OLT reports it. Many
    # customers can sit behind one ONU (DeltaNet's ONUs are transparent
    # bridges), so this is a plain many-to-one string -- no unique constraint,
    # no join table -- the same shape as network_device_id/upstream_provider_id.
    onu_mac_address = db.Column(db.String(20), nullable=True, index=True)
    # The customer's OWN router, as the OLT's MAC-learning table sees it.
    # Unlike onu_mac_address -- which is the ONU's address and therefore
    # SHARED by everyone behind that transparent bridge -- this identifies
    # exactly one customer, which is what lets the OLT place them without
    # anyone having to know which ONU they are on.
    cpe_mac_address = db.Column(db.String(20), nullable=True, index=True)
    # Free-text staff notes about this subscription (shown on the
    # Subscriptions card). Capped at CUSTOMER_NOTES_MAX_LEN on write.
    notes = db.Column(db.Text, nullable=True)
    # When that CPE was last located. Null means never. Compared against the
    # newest completed cpe_locations job to tell a confirmed placement from a
    # remembered one -- see the tree's "last seen" marker.
    onu_last_seen_at = db.Column(db.DateTime, nullable=True)
    payments = db.relationship('Payment', backref='customer', lazy=True, cascade="all, delete-orphan")
    generated_receipts = db.relationship('GeneratedReceipt', back_populates='customer', cascade="all, delete-orphan")
    addon_purchases = db.relationship('AddonPurchase', backref='customer', lazy=True, cascade="all, delete-orphan")
    service_status = db.relationship('ServiceStatus', backref='customer', lazy=True, cascade="all, delete-orphan")
    support_tickets = db.relationship('SupportTicket', backref='customer', lazy=True, cascade="all, delete-orphan")
    feedback = db.relationship('CustomerFeedback', backref='customer', lazy=True, cascade="all, delete-orphan")
    payment_reminders = db.relationship('PaymentReminder', backref='customer', lazy=True, cascade="all, delete-orphan")
    whatsapp_notifications_enabled = db.Column(db.Boolean, default=True)
    # A MAC identifies one physical device, so two customers cannot own the
    # same one. The create/update endpoints check first for a friendly error
    # naming the holder; this is the backstop that survives a race between
    # two concurrent writes. NULLs do not collide in either Postgres or
    # SQLite, so the many customers with no CPE recorded are unaffected.
    __table_args__ = (
        db.UniqueConstraint('tenant_id', 'cpe_mac_address',
                            name='uq_customer_tenant_cpe_mac'),
        db.Index('ix_customer_reseller_id', 'reseller_id'),
    )
    # In the Customer model, add a property:
    @property
    def subscription_plan_dict(self):
        if self.subscription_plan:
            return self.subscription_plan.to_dict()
        return None

class SubscriptionPlan(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    price = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    cost = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False, default=0.0)
    billing_cycle = db.Column(db.String(20), nullable=False)
    status = db.Column(db.String(50), default='active') # active, inactive
    # Multi-currency (see docs/superpowers/specs/2026-08-27-multi-currency-accounting-design.md):
    # a Customer inherits its price/currency from its plan, the same way it
    # already inherits price/billing_cycle -- no separate per-customer override.
    currency = db.Column(db.String(3), db.ForeignKey('currency.code'), nullable=False, default='USD')

    customers = db.relationship('Customer', backref='subscription_plan', lazy=True)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'price': float(self.price),
            'cost': float(self.cost),
            'billing_cycle': self.billing_cycle,
            'status': self.status,
            'currency': self.currency or 'USD'
        }

class Sector(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    # Unique per tenant, not globally: different tenants may use the same sector name.
    name = db.Column(db.String(100), nullable=False)
    __table_args__ = (db.UniqueConstraint('tenant_id', 'name', name='uq_sector_tenant_name'),)

    def to_dict(self):
        return {'id': self.id, 'name': self.name}

class Supplier(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(20), nullable=True)
    balance = db.Column(db.Numeric(18, 4, asdecimal=False), default=0.0)
    address = db.Column(db.String(200), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'phone': self.phone,
            'balance': float(self.balance),
            'address': self.address,
            'notes': self.notes,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S')
        }

class SupplierPayment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey('supplier.id'), nullable=False)
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    payment_date = db.Column(db.DateTime, default=datetime.utcnow)
    payment_method = db.Column(db.String(50), nullable=True)
    reference_note = db.Column(db.Text, nullable=True)
    # How the money moved: None/'cash' or 'whish' (the business's Whish account).
    # Splits the Daily Cash flow into its cash and Whish columns.
    paid_via = db.Column(db.String(10), nullable=True)

    supplier = db.relationship('Supplier', backref='payments', lazy=True)

    def to_dict(self):
        return {
            'id': self.id,
            'supplier_id': self.supplier_id,
            'amount': float(self.amount),
            'payment_date': self.payment_date.strftime('%Y-%m-%d %H:%M:%S'),
            'payment_method': self.payment_method,
            'reference_note': self.reference_note,
            'paid_via': self.paid_via or 'cash'
        }

class BalanceLog(db.Model):
    """One row per change of a Reseller's, Supplier's or Customer's balance:
    what it was, what it became, and why. Written automatically by the
    _log_balance_changes before_flush listener, so every code path that moves
    a balance (payments, credits, renewals, manual edits, ...) is covered
    without each call site having to remember. Exactly one of reseller_id /
    supplier_id / customer_id is set."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    reseller_id = db.Column(db.Integer, db.ForeignKey('reseller.id'), nullable=True, index=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey('supplier.id'), nullable=True, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=True, index=True)
    balance_before = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    balance_after = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    reason = db.Column(db.String(300), nullable=True)
    changed_by = db.Column(db.String(100), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    reseller = db.relationship('Reseller', backref=db.backref('balance_logs', lazy=True, cascade='all, delete-orphan'))
    supplier = db.relationship('Supplier', backref=db.backref('balance_logs', lazy=True, cascade='all, delete-orphan'))
    customer = db.relationship('Customer', backref=db.backref('balance_logs', lazy=True, cascade='all, delete-orphan'))

    def to_dict(self):
        before, after = float(self.balance_before), float(self.balance_after)
        return {
            'id': self.id,
            'reseller_id': self.reseller_id,
            'supplier_id': self.supplier_id,
            'customer_id': self.customer_id,
            'balance_before': before,
            'balance_after': after,
            'change': round(after - before, 4),
            'reason': self.reason,
            'changed_by': self.changed_by,
            # UTC, marked as such so the browser shows local time.
            'date': self.created_at.strftime('%Y-%m-%dT%H:%M:%SZ'),
        }


class SubmitGuard(db.Model):
    """One row per money request just accepted, so the same request sent twice
    in a few seconds (a double click, a retry after a slow network) is refused
    instead of recorded twice. `key` is a hash of tenant, user, method, path
    and body; the unique index is what makes two simultaneous copies collide,
    across every server worker. Rows are short-lived: see no_double_submit()."""
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(64), nullable=False, unique=True)
    # Hash of tenant + user: any other write by the same user clears their
    # rows, so "pay, revert, pay again" is not mistaken for a double click.
    who = db.Column(db.String(64), nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)


class AuditLog(db.Model):
    """One row per create / edit / delete of a financial record: who, when,
    and what changed. Written by the _write_audit_log after_flush listener,
    so every code path (routes, scheduler, AI connector) is covered without
    each call site having to remember. Never edited or deleted by the app.

    `changes` is JSON: for 'update' {field: [old, new]}; for 'create' and
    'delete' the record's full values, so a deleted record can still be read
    here. entity_id / party_id are plain integers, not foreign keys: the row
    they name may be gone, and the log must outlive it."""
    __table_args__ = (
        db.Index('ix_audit_log_tenant_created', 'tenant_id', 'created_at'),
        db.Index('ix_audit_log_tenant_entity', 'tenant_id', 'entity', 'entity_id'),
        db.Index('ix_audit_log_tenant_party', 'tenant_id', 'party_type', 'party_id'),
    )
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False)
    entity = db.Column(db.String(40), nullable=False)
    entity_id = db.Column(db.Integer, nullable=True)
    action = db.Column(db.String(10), nullable=False)  # 'create' | 'update' | 'delete'
    # Whose account the record belongs to, for "history of this customer".
    party_type = db.Column(db.String(20), nullable=True)  # customer | reseller | supplier | employee | upstream
    party_id = db.Column(db.Integer, nullable=True)
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=True)
    changes = db.Column(db.Text, nullable=False)
    # Why: the reason the user typed when deleting a record or reopening a day.
    note = db.Column(db.String(300), nullable=True)
    changed_by = db.Column(db.String(100), nullable=True)  # None = system (scheduler, webhook)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'entity': self.entity,
            'entity_id': self.entity_id,
            'action': self.action,
            'party_type': self.party_type,
            'party_id': self.party_id,
            'amount': float(self.amount) if self.amount is not None else None,
            'changes': json.loads(self.changes or '{}'),
            'note': self.note,
            'changed_by': self.changed_by,
            # UTC, marked as such so the browser shows local time.
            'date': self.created_at.strftime('%Y-%m-%dT%H:%M:%SZ'),
        }


class LedgerAccount(db.Model):
    """One account in a tenant's chart of accounts (books, roadmap 1C).
    `key` is the stable code name the posting code uses; `number` is for
    display and ordering."""
    __table_args__ = (
        db.Index('ux_ledger_account_tenant_key', 'tenant_id', 'key', unique=True),
    )
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    key = db.Column(db.String(60), nullable=False)
    number = db.Column(db.Integer, nullable=False)
    name = db.Column(db.String(120), nullable=False)
    type = db.Column(db.String(10), nullable=False)  # asset | liability | equity | income | expense
    party_type = db.Column(db.String(20), nullable=True)  # set on per-party control accounts


class JournalEntry(db.Model):
    """One balanced posting: its lines' debits equal their credits."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    entry_date = db.Column(db.Date, nullable=False)
    kind = db.Column(db.String(12), nullable=False)  # event | opening | correction | unexplained
    memo = db.Column(db.String(300), nullable=True)
    created_by = db.Column(db.String(100), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class JournalLine(db.Model):
    """One debit or credit against an account. entry_date is copied from the
    entry so range queries need no join. source_* names the record that
    caused it; party_* the customer / reseller / supplier it concerns."""
    __table_args__ = (
        db.Index('ix_journal_line_tenant_account_date', 'tenant_id', 'account_id', 'entry_date'),
        db.Index('ix_journal_line_source', 'source_type', 'source_id'),
        db.Index('ix_journal_line_tenant_party', 'tenant_id', 'party_type', 'party_id'),
    )
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    entry_id = db.Column(db.Integer, db.ForeignKey('journal_entry.id'), nullable=False)
    account_id = db.Column(db.Integer, db.ForeignKey('ledger_account.id'), nullable=False)
    party_type = db.Column(db.String(20), nullable=True)
    party_id = db.Column(db.Integer, nullable=True)
    debit = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False, default=0)
    credit = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False, default=0)
    source_type = db.Column(db.String(30), nullable=True)
    source_id = db.Column(db.Integer, nullable=True)
    entry_date = db.Column(db.Date, nullable=False)


class LedgerStartLine(db.Model):
    """What a source record contributed to the opening balances when the
    books were started, one row per desired line (unnetted): amount is signed
    (+debit / -credit), day is that line's own day. day is NULL only on rows
    written without one; those are dated by matching (_date_start_lines)."""
    __table_args__ = (
        db.Index('ix_ledger_start_line_source', 'source_type', 'source_id'),
    )
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    source_type = db.Column(db.String(30), nullable=False)
    source_id = db.Column(db.Integer, nullable=False)
    account_key = db.Column(db.String(60), nullable=False)
    party_type = db.Column(db.String(20), nullable=True)
    party_id = db.Column(db.Integer, nullable=True)
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    day = db.Column(db.Date, nullable=True)


class LedgerState(db.Model):
    """One row per tenant: when the books started and the last check result."""
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), primary_key=True)
    started_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    start_day = db.Column(db.Date, nullable=False)
    opening_entry_id = db.Column(db.Integer, nullable=True)
    last_check_at = db.Column(db.DateTime, nullable=True)
    last_check = db.Column(db.Text, nullable=True)  # JSON


class LedgerProblem(db.Model):
    """A posting that failed, kept so the books check can report it."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    source_type = db.Column(db.String(30), nullable=False)
    source_id = db.Column(db.Integer, nullable=True)
    error = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class ExpenseCategory(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    # Unique per tenant, not globally.
    name = db.Column(db.String(100), nullable=False)
    __table_args__ = (db.UniqueConstraint('tenant_id', 'name', name='uq_expense_category_tenant_name'),)
    expenses = db.relationship('Expense', backref='category', lazy=True)

    def to_dict(self):
        return {'id': self.id, 'name': self.name}


# Seeded for every new tenant (register()) and backfilled onto existing ones
# (migration f9c1a2e4b8d0) so every business starts with the categories most
# businesses need; the owner can still add as many custom ones as they like.
DEFAULT_EXPENSE_CATEGORIES = ['Rent', 'Payroll', 'Electricity']


def seed_default_expense_categories(tenant_id):
    existing = {c.name for c in ExpenseCategory.query.filter_by(tenant_id=tenant_id).all()}
    for name in DEFAULT_EXPENSE_CATEGORIES:
        if name not in existing:
            db.session.add(ExpenseCategory(tenant_id=tenant_id, name=name))


def get_or_create_payroll_category(tenant_id):
    """The Payroll category should always exist (seeded at signup / backfilled by
    migration) -- this is a defensive fallback for the rare case it's missing
    (e.g. deleted), so recording a payroll payment never hard-fails on it."""
    category = ExpenseCategory.query.filter_by(tenant_id=tenant_id, name='Payroll').first()
    if not category:
        category = ExpenseCategory(tenant_id=tenant_id, name='Payroll')
        db.session.add(category)
        db.session.flush()
    return category


_MONEY_ACCOUNTS = ('cash', 'whish')


class CashEntry(db.Model):
    """A manual cash-in (money received that isn't a customer/reseller payment)
    on the cash box or the Whish account. Feeds the Daily Cash flow."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    account = db.Column(db.String(10), nullable=False)  # 'cash' | 'whish'
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    reason = db.Column(db.String(200), nullable=False)
    # Typed calendar date at midnight, same convention as Expense.date.
    date = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    created_by = db.relationship('User', foreign_keys=[created_by_id], lazy=True)

    def to_dict(self):
        return {
            'id': self.id,
            'account': self.account,
            'amount': float(self.amount),
            'reason': self.reason,
            'date': self.date.strftime('%Y-%m-%d'),
            'created_by': self.created_by.username if self.created_by else None,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }


class AccountTransfer(db.Model):
    """Money moved between the cash box and the Whish account. Not income or
    expense: it moves each channel's balance but not the combined total."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    from_account = db.Column(db.String(10), nullable=False)
    to_account = db.Column(db.String(10), nullable=False)
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    note = db.Column(db.String(200), nullable=True)
    date = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    created_by = db.relationship('User', foreign_keys=[created_by_id], lazy=True)

    def to_dict(self):
        return {
            'id': self.id,
            'from_account': self.from_account,
            'to_account': self.to_account,
            'amount': float(self.amount),
            'note': self.note,
            'date': self.date.strftime('%Y-%m-%d'),
            'created_by': self.created_by.username if self.created_by else None,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }


class DayClose(db.Model):
    """A closed day: the cash and Whish balances counted by staff against what
    the register expected. The difference becomes an over/short adjustment on
    that day, and every day up to the latest close is locked against staff
    edits (see docs/superpowers/specs/2026-10-06-day-close-design.md)."""
    __table_args__ = (db.UniqueConstraint('tenant_id', 'day', name='uq_day_close_tenant_day'),)
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    day = db.Column(db.Date, nullable=False)
    expected_cash = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    counted_cash = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    expected_whish = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    counted_whish = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    note = db.Column(db.String(200), nullable=True)
    closed_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    closed_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    closed_by = db.relationship('User', foreign_keys=[closed_by_id], lazy=True)

    @property
    def cash_diff(self):
        return round(float(self.counted_cash) - float(self.expected_cash), 4)

    @property
    def whish_diff(self):
        return round(float(self.counted_whish) - float(self.expected_whish), 4)

    def to_dict(self, zone=None):
        closed_local = None
        if zone is not None and self.closed_at:
            closed_local = self.closed_at.replace(tzinfo=timezone.utc).astimezone(zone).strftime('%Y-%m-%d %H:%M')
        return {
            'id': self.id,
            'day': self.day.isoformat(),
            'expected_cash': float(self.expected_cash),
            'counted_cash': float(self.counted_cash),
            'cash_diff': self.cash_diff,
            'expected_whish': float(self.expected_whish),
            'counted_whish': float(self.counted_whish),
            'whish_diff': self.whish_diff,
            'note': self.note,
            'closed_by': self.closed_by.username if self.closed_by else None,
            'closed_at': (self.closed_at.isoformat() + 'Z') if self.closed_at else None,
            'closed_at_local': closed_local,
        }


class Expense(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    category_id =  db.Column(db.Integer, db.ForeignKey('expense_category.id'), nullable=False)
    supplier_id = db.Column(db.Integer, db.ForeignKey('supplier.id'), nullable=True)
    # Set when this expense IS a payroll payment (see record_employee_payment /
    # add_expense) -- what actually identifies a payroll expense for reporting
    # purposes, independent of whatever the category happens to be named.
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id'), nullable=True)
    # Only meaningful with employee_id: this payroll payment was an advance
    # (paid ahead of the salary accrual), so reports can tell the two apart.
    is_advance = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    is_credit = db.Column(db.Boolean, default=False)
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    description = db.Column(db.String(200), nullable=False)
    date = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    # How the money moved: None/'cash' or 'whish' (the business's Whish account).
    # Splits the Daily Cash flow into its cash and Whish columns.
    paid_via = db.Column(db.String(10), nullable=True)

    supplier = db.relationship('Supplier', backref='expenses', lazy=True)
    employee = db.relationship('Employee', backref='expense_payments', lazy=True)

    def to_dict(self):
        return {
            'id': self.id,
            'category': self.category.name,
            'supplier_name': self.supplier.name if self.supplier else None,
            'supplier_id': self.supplier_id,
            'employee_name': self.employee.name if self.employee else None,
            'employee_id': self.employee_id,
            'is_advance': bool(self.is_advance),
            'is_credit': self.is_credit,
            'amount': float(self.amount),
            'description': self.description,
            'date': self.date.strftime('%Y-%m-%d'),
            'paid_via': self.paid_via or 'cash'
        }

# --- Payroll: Employee is a party you owe money to, exactly like Supplier.
# SalaryCharge is the "what's owed" ledger (salary/bonus/deduction, mirrors
# Expense.is_credit=True); SalaryPayment is disbursements incl. advances
# (mirrors SupplierPayment). balance = sum(charges) - sum(payments).
class Employee(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    monthly_salary = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False, default=0.0)
    hire_date = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    # Salary is accrued only for cycles ending after this moment. Stamped when
    # the employee is added or reactivated, so neither creates salary owed for
    # months already past (anything owed from before is entered by hand).
    # NULL (rows older than this column) = accrue from the last salary charge.
    accrual_start = db.Column(db.DateTime, nullable=True)
    active = db.Column(db.Boolean, default=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    balance = db.Column(db.Numeric(18, 4, asdecimal=False), default=0.0)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', foreign_keys=[user_id])

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'monthly_salary': float(self.monthly_salary),
            'hire_date': self.hire_date.strftime('%Y-%m-%d'),
            'active': self.active,
            'user_id': self.user_id,
            'balance': float(self.balance),
            'notes': self.notes,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S')
        }

class SalaryCharge(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id'), nullable=False)
    type = db.Column(db.String(20), nullable=False)  # 'salary' | 'bonus' | 'deduction'
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    period = db.Column(db.String(7), nullable=False)  # 'YYYY-MM'
    date = db.Column(db.DateTime, default=datetime.utcnow)
    reason = db.Column(db.String(200), nullable=True)

    employee = db.relationship('Employee', backref='charges', lazy=True)

    def to_dict(self):
        return {
            'id': self.id,
            'employee_id': self.employee_id,
            'type': self.type,
            'amount': float(self.amount),
            'period': self.period,
            'date': self.date.strftime('%Y-%m-%d %H:%M:%S'),
            'reason': self.reason
        }

class SalaryPayment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey('employee.id'), nullable=False)
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    payment_date = db.Column(db.DateTime, default=datetime.utcnow)
    method = db.Column(db.String(50), nullable=True)
    is_advance = db.Column(db.Boolean, default=False)
    note = db.Column(db.Text, nullable=True)

    employee = db.relationship('Employee', backref='payments', lazy=True)

    def to_dict(self):
        return {
            'id': self.id,
            'employee_id': self.employee_id,
            'amount': float(self.amount),
            'payment_date': self.payment_date.strftime('%Y-%m-%d %H:%M:%S'),
            'method': self.method,
            'is_advance': self.is_advance,
            'note': self.note
        }

# --- Estimated vs. real profit: one row per tenant per calendar month.
# Only ever upserted for the CURRENT month (see recalculate_estimated_profit
# below) -- once the calendar rolls into a new month nothing targets last
# month's row again, which is what makes it a frozen historical record.
class MonthlyProfitEstimate(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    month = db.Column(db.String(7), nullable=False)  # 'YYYY-MM'
    estimated_income = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False, default=0.0)
    estimated_cost = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False, default=0.0)
    # Monthly salaries of the employees active that month (see
    # recalculate_estimated_profit). Months frozen before this column existed
    # read 0 -- they never included payroll.
    estimated_payroll = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False, default=0.0, server_default='0')
    estimated_profit = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False, default=0.0)  # denormalized: income - cost - payroll
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint('tenant_id', 'month', name='uq_monthly_profit_estimate_tenant_month'),)

    def to_dict(self):
        return {
            'id': self.id,
            'month': self.month,
            'estimated_income': float(self.estimated_income),
            'estimated_cost': float(self.estimated_cost),
            'estimated_payroll': float(self.estimated_payroll or 0),
            'estimated_profit': float(self.estimated_profit),
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M:%S') if self.updated_at else None
        }

class Payment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False, index=True)
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    # Multi-currency (see docs/superpowers/specs/2026-08-27-multi-currency-accounting-design.md).
    # `currency` is the currency `amount` is denominated in (inherited from the
    # customer's subscription_plan.currency at the moment this payment was
    # created). `fx_rate_to_reporting` is the rate used to convert `amount`
    # into the tenant's reporting_currency AT THAT MOMENT -- frozen forever,
    # never recomputed when new ExchangeRate rows are added later. This is the
    # actual historical rate-locking mechanism. NOTE: as of this PR, only the
    # explicit POST /api/payments (add_payment) path locks these correctly --
    # other Payment-creation call sites (recurring/backdated billing,
    # renewals, partial-payment splits) still use the plain defaults below;
    # see the spec's Non-goals for why, and for the follow-up needed.
    currency = db.Column(db.String(3), db.ForeignKey('currency.code'), nullable=False, default='USD')
    fx_rate_to_reporting = db.Column(db.Numeric(18, 8), nullable=False, default=1)
    reason = db.Column(db.String(255), nullable=True)
    # `collected` and `paid` are two independent, sequential booleans, not
    # synonyms -- a payment goes uncollected -> collected -> paid, and only
    # `paid` moves money against `customer.balance`. `collected` means a
    # field agent has physically received cash but it is NOT YET CONFIRMED;
    # it deliberately does not touch the customer's balance and is excluded
    # from "amount owed" totals (see the collect branch of mark_paid). `paid`
    # means admin/finance has confirmed the collection (or collected it
    # directly themselves) -- this is the only state that credits the
    # customer's balance. Both can independently be True (normal end state)
    # or `collected=True, paid=False` (the normal in-flight state);
    # `paid=True, collected=False` also happens when admin/finance collects
    # and confirms in one step, bypassing a separate field-agent handoff.
    paid = db.Column(db.Boolean, default=False, index=True)
    paid_at = db.Column(db.DateTime, nullable=True)
    collected = db.Column(db.Boolean, default=False, index=True)
    collected_at = db.Column(db.DateTime, nullable=True)
    collected_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    collected_amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=True)
    received_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    date = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    pre_payment = db.Column(db.Boolean, default=False)
    is_gratis = db.Column(db.Boolean, nullable=False, default=False)
    gratis_note = db.Column(db.Text, nullable=True)
    reverted_at = db.Column(db.DateTime, nullable=True)
    reverted_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    revert_reason = db.Column(db.Text, nullable=True)
    is_refund = db.Column(db.Boolean, nullable=False, default=False)
    refund_reason = db.Column(db.Text, nullable=True)
    refunded_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    refunded_at = db.Column(db.DateTime, nullable=True)
    # Set by either Whish-collection flow (the per-Payment CustomerPaymentLink
    # success callback, or the tenant-wide self-service page's checkout) --
    # neither sets received_by_id (no staff current_user to attribute it to),
    # so collected_via is how the frontend shows "via Whish" instead of
    # nothing. None means staff-collected/legacy. See the 2026-08-27 plan
    # amendment's investigation note.
    # 'whish_transfer' is set by staff (PUT /api/payments/<id>/method) for money
    # the customer sent straight to the business's Whish account, outside the
    # payment-link gateway -- not cash, so the daily cash report skips it too.
    collected_via = db.Column(db.String(20), nullable=True)  # None | 'whish' | 'whish_transfer'
    whish_transaction_number = db.Column(db.String(64), nullable=True)
    # Paid out of credit the customer already had (no money changed hands) by
    # apply_customer_balance_to_unpaid_payments -- see
    # docs/superpowers/specs/2026-10-05-receive-payment-and-statement-design.md.
    settled_from_credit = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    # Lost-credit review of rows the pre-fix settlement auto-paid (and wrongly
    # took off the balance a second time): None | 'restored' | 'dismissed'.
    credit_review = db.Column(db.String(10), nullable=True)
    addon_purchases = db.relationship('AddonPurchase', backref='payment', lazy=True)

    collected_by = db.relationship('User', foreign_keys=[collected_by_id])
    received_by = db.relationship('User', foreign_keys=[received_by_id])
    reverted_by = db.relationship('User', foreign_keys=[reverted_by_id])
    refunded_by = db.relationship('User', foreign_keys=[refunded_by_id])

    __table_args__ = (
        db.Index('ix_payment_tenant_date', tenant_id, date),
        db.Index('ix_payment_tenant_paid_or_billed', tenant_id, func.coalesce(paid_at, date)),
        db.Index('ix_payment_tenant_received', tenant_id, func.coalesce(collected_at, paid_at)),
    )


def _signed_payment_amount():
    """SQL: a payment's amount as revenue -- negative for a refund row, which
    gives money back in the month it was paid out (the original payment keeps
    its own month, so a closed month is never rewritten)."""
    # Keep payment-window COALESCE arguments in index order: (paid_at, date)
    # for revenue and (collected_at, paid_at) for receipts.
    return db.case((Payment.is_refund.is_(True), -Payment.amount), else_=Payment.amount)


def _payment_not_reverted():
    """SQL filter: the payment's current collection was not reverted.
    reverted_at is never cleared (it stays as the audit trail of the last
    revert), so a bill reverted and then paid again still has it set -- its
    new paid_at/collected_at, stamped after the revert, is what says the
    revert is no longer in effect."""
    return db.or_(
        Payment.reverted_at.is_(None),
        Payment.reverted_at < func.coalesce(Payment.collected_at, Payment.paid_at),
    )


class GeneratedReceipt(db.Model):
    """A collection slip for one unpaid bill, generated by month and printed.
    `receipt_number` is sequential per business (ReceiptCounter), given once
    when the slip is generated and never reused; a slip cannot be deleted, so
    it cannot be regenerated with different figures. It only disappears with
    its bill or customer, which History records."""
    __table_args__ = (
        db.Index('uq_generated_receipt_tenant_number', 'tenant_id', 'receipt_number', unique=True),
    )
    id = db.Column(db.Integer, primary_key=True)
    receipt_number = db.Column(db.Integer, nullable=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False)
    payment_id = db.Column(db.Integer, db.ForeignKey('payment.id'), nullable=False, unique=True)
    billing_date = db.Column(db.DateTime, nullable=False)
    generation_date = db.Column(db.DateTime, default=datetime.utcnow)
    print_count = db.Column(db.Integer, default=0)
    last_printed_date = db.Column(db.DateTime)
    receipt_data = db.Column(db.Text, nullable=False) # Stores a JSON snapshot of the receipt
    customer = db.relationship('Customer', back_populates='generated_receipts')


class ReceiptCounter(db.Model):
    """The last slip number a business has issued. Locked while numbers are
    taken, so two people generating slips at once never share a number, and
    the count only ever goes up: a number is not reused even if its slip is
    later removed with its bill."""
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), primary_key=True)
    last_number = db.Column(db.Integer, nullable=False, default=0)


class CustomerPaymentLink(db.Model):
    """One Whish payment link generated for a specific customer Payment. The
    single-use, signed-token security boundary for the public payment page
    and Whish callback. Parallel to BillingPaymentAttempt (platform billing)
    but scoped to Payment/Customer, not Tenant. See
    docs/superpowers/specs/2026-08-27-tenant-whish-customer-payments-design.md
    (Data model, Security model sections) for the full rationale, including
    why there are two tokens (view_token: repeatable, read-only;
    callback_token: single-use, can flip Payment.paid)."""
    __tablename__ = "customer_payment_link"
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False, index=True)
    payment_id = db.Column(db.Integer, db.ForeignKey('payment.id'), nullable=False, index=True)
    # Snapshotted at creation, NOT re-read from Payment at checkout/callback
    # time -- see the staleness guard below for what happens if Payment.amount
    # changes after this snapshot.
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    currency = db.Column(db.String(3), db.ForeignKey('currency.code'), nullable=False)
    view_token = db.Column(db.String(64), unique=True, nullable=False, index=True)
    callback_token = db.Column(db.String(64), nullable=False)
    whish_external_id = db.Column(db.String(64), unique=True, nullable=True, index=True)
    whish_transaction_number = db.Column(db.String(64), nullable=True)
    status = db.Column(db.String(10), nullable=False, default='pending', index=True)  # pending, succeeded, failed, expired, stale
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    completed_at = db.Column(db.DateTime, nullable=True)

    payment = db.relationship('Payment')
    customer = db.relationship('Customer')

    def to_dict(self):
        return {
            'id': self.id, 'customer_id': self.customer_id, 'payment_id': self.payment_id,
            'amount': float(self.amount), 'currency': self.currency,
            'whish_transaction_number': self.whish_transaction_number,
            'status': self.status,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            'expires_at': self.expires_at.strftime('%Y-%m-%d %H:%M:%S'),
            'completed_at': self.completed_at.strftime('%Y-%m-%d %H:%M:%S') if self.completed_at else None,
        }


class CustomerWhishPaymentAttempt(db.Model):
    """One row per checkout attempt from the tenant-wide self-service Whish
    payment page (2026-08-27 plan amendment). Not addressed by its own
    view_token, unlike CustomerPaymentLink -- that model is shaped around
    exactly one known Payment/amount (its staleness guard exists to
    invalidate the link when that Payment changes); this page's whole point
    is an amount the customer decides, potentially applied across several
    Payment rows, so a failed attempt just means the customer fills the form
    again on the same static tenant page. Exists to carry a callback_token
    through the Whish redirect round-trip and to record, after the fact, how
    a successful payment was applied (support/debugging, Task 13's report)."""
    __tablename__ = "customer_whish_payment_attempt"
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False, index=True)
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    currency = db.Column(db.String(3), db.ForeignKey('currency.code'), nullable=False, default='USD')
    callback_token = db.Column(db.String(64), nullable=False)
    whish_external_id = db.Column(db.String(64), nullable=True, unique=True, index=True)
    whish_transaction_number = db.Column(db.String(64), nullable=True)  # same TBD-real-param-name caveat as CustomerPaymentLink's (Task 9) -- see Task 18
    status = db.Column(db.String(20), nullable=False, default='pending')  # pending | succeeded | failed
    applied_to_debt = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=True)
    applied_as_prepayment = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=True)
    prepayment_id = db.Column(db.Integer, db.ForeignKey('payment.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime, nullable=True)

    customer = db.relationship('Customer')
    prepayment = db.relationship('Payment', foreign_keys=[prepayment_id])


class AddonPurchase(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False)
    description = db.Column(db.String(200))
    purchase_date = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    paid = db.Column(db.Boolean, default=False)
    payment_id = db.Column(db.Integer, db.ForeignKey('payment.id'), nullable=True)
    notes = db.Column(db.String(200))


class BusinessSettings(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    logo_url = db.Column(db.String(500), nullable=True)  # URL or path to the logo image
    business_name = db.Column(db.String(200), nullable=False)
    address = db.Column(db.String(500), nullable=False)
    mobile = db.Column(db.String(20), nullable=False)
    email = db.Column(db.String(100), nullable=True)
    website = db.Column(db.String(200), nullable=True)
    # On-prem only: the externally reachable base URL of this install, used for
    # the WhatsApp webhook display and customer-facing payment links.
    public_url = db.Column(db.String(300), nullable=True)
    # Which of the 3 network-integration shapes this tenant uses (see
    # docs/superpowers/specs/2026-08-12-network-enforcement-design.md):
    # 'none' (default, no network integration), 'upstream_bridge' (subreseller
    # of an upstream's RADIUS portal -- see UpstreamProvider), or
    # 'local_mikrotik' (tenant owns the edge -- see NetworkDevice).
    network_mode = db.Column(db.String(20), nullable=False, default='none')
    # 'direct'  -- the cloud calls devices itself (today's behaviour, and the
    #              only thing that works when ServiceBills runs on the LAN).
    # 'agent'   -- calls are relayed through the tenant's NetworkAgent.
    network_access_mode = db.Column(db.String(10), nullable=False, default='direct',
                                    server_default='direct')
    # Phase 3: per-tenant opt-in for automated (scheduled) upstream RADIUS
    # status sync, instead of the staff-only manual "Refresh" button. Off by
    # default -- deliberately opt-in/beta per the product decision to roll
    # this out per-tenant rather than making it default-on for everyone,
    # given the upstream-portal scrapers' documented fragility. Read-only:
    # this flag only controls whether upstream_last_status/expiry get
    # refreshed automatically; it never triggers a suspend/unsuspend action.
    upstream_sync_automation_enabled = db.Column(db.Boolean, nullable=False, default=False)
    # Multi-currency accounting for THIS tenant's own customer billing (see
    # docs/superpowers/specs/2026-08-27-multi-currency-accounting-design.md).
    # Off by default, same opt-in precedent as upstream_sync_automation_enabled
    # above -- an opted-out tenant sees zero behavior change. reporting_currency
    # exists regardless of the flag: it is "this tenant's one currency" for a
    # single-currency tenant too, so report-aggregation code has exactly one
    # path (always convert-and-sum) rather than a flag-gated branch.
    multi_currency_enabled = db.Column(db.Boolean, nullable=False, default=False)
    reporting_currency = db.Column(db.String(3), db.ForeignKey('currency.code'), nullable=False, default='USD')
    # AI connector (MCP) may make changes, not just read. Off until an admin turns it on.
    ai_connector_writes_enabled = db.Column(db.Boolean, nullable=False, default=False,
                                            server_default=db.false())
    # Cash on hand at the START of cash_opening_date -- the anchor the Daily
    # Cash report's running balance counts forward from. Both null = not set
    # (the report then shows only the day's in/out/net).
    cash_opening_date = db.Column(db.Date, nullable=True)
    cash_opening_amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=True)
    # Whish account balance at the start of the same cash_opening_date.
    whish_opening_amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=True)
    # IANA zone the business's days are counted in (Daily Cash, day close/lock).
    timezone = db.Column(db.String(64), nullable=False, default='Asia/Beirut', server_default='Asia/Beirut')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def to_dict(self):
        l_url = self.logo_url
        if l_url and not l_url.startswith('/') and not l_url.startswith('http'):
            l_url = storage.url(l_url)
        if not l_url:
            l_url = DEFAULT_LOGO_URL

        return {
            'id': self.id,
            'logo_url': l_url,
            'business_name': self.business_name,
            'address': self.address,
            'mobile': self.mobile,
            'email': self.email,
            'website': self.website,
            'public_url': self.public_url,
            'network_mode': self.network_mode or 'none',
            'network_access_mode': self.network_access_mode or 'direct',
            'upstream_sync_automation_enabled': bool(self.upstream_sync_automation_enabled),
            'multi_currency_enabled': bool(self.multi_currency_enabled),
            'reporting_currency': self.reporting_currency or 'USD',
            'timezone': self.timezone or DEFAULT_TIMEZONE,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M:%S')
        }

class WhatsAppSettings(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    # Mode: 'deeplink' (manual button) or 'api' (auto-send via Meta Cloud API)
    mode = db.Column(db.String(20), nullable=False, default='deeplink')
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    # Meta Cloud API credentials
    phone_number_id = db.Column(db.String(100), nullable=True)
    business_account_id = db.Column(db.String(100), nullable=True)
    app_id = db.Column(db.String(100), nullable=True)
    app_secret = db.Column(EncryptedString, nullable=True)      # encrypted at rest
    access_token = db.Column(EncryptedString, nullable=True)    # encrypted at rest
    api_version = db.Column(db.String(20), nullable=True, default='v19.0')
    # Message templates (template names registered in Meta Business Manager)
    template_payment_paid = db.Column(db.String(200), nullable=True, default='payment_confirmation')
    template_subscription_created = db.Column(db.String(200), nullable=True, default='subscription_created')
    template_subscription_renewed = db.Column(db.String(200), nullable=True, default='subscription_renewal')
    template_payment_reminder = db.Column(db.String(200), nullable=True, default='payment_reminder')
    template_current_balance = db.Column(db.String(200), nullable=True, default='current_balance')
    template_forward_alert = db.Column(db.String(200), nullable=True, default='customer_reply_alert')
    template_bulk_outage = db.Column(db.String(200), nullable=True, default='outage_alert')
    template_bulk_maintenance = db.Column(db.String(200), nullable=True, default='maintenance_alert')
    template_bulk_feature = db.Column(db.String(200), nullable=True, default='feature_update')
    template_bulk_offer = db.Column(db.String(200), nullable=True, default='special_offer')
    # Sent automatically when a CustomerPaymentLink is created (see
    # docs/superpowers/plans/2026-08-27-tenant-whish-customer-payments.md,
    # Task 11) -- BODY has zero {{n}} placeholders by design, a URL button's
    # {{1}} is filled from the link's view_token instead.
    template_payment_link = db.Column(db.String(200), nullable=True, default='payment_link')
    template_reseller_credit_added = db.Column(db.String(200), nullable=True, default='reseller_credit_added')
    template_reseller_discount_applied = db.Column(db.String(200), nullable=True, default='reseller_discount_applied')
    template_reseller_customer_renewed = db.Column(db.String(200), nullable=True, default='reseller_customer_renewed')
    template_reseller_payment_collected = db.Column(db.String(200), nullable=True, default='reseller_payment_collected')
    # Template language code
    template_language = db.Column(db.String(20), nullable=True, default='en')
    # Deep-link message templates (plain text for wa.me links)
    deeplink_msg_payment = db.Column(db.Text, nullable=True,
        default='Dear {customer_name}, your payment of ${amount} has been received. Thank you!')
    deeplink_msg_renewal = db.Column(db.Text, nullable=True,
        default='Dear {customer_name}, your subscription has been renewed until {expiry_date}. Thank you!')
    deeplink_msg_payment_link = db.Column(db.Text, nullable=True,
        default='Hi {customer_name}, here is your payment link: {pay_url}')
    deeplink_msg_payment_reminder = db.Column(db.Text, nullable=True,
        default='Dear {customer_name}, this is a friendly reminder that your subscription payment is due. Balance: ${balance}. Thank you!')
    deeplink_msg_current_balance = db.Column(db.Text, nullable=True,
        default='Dear {customer_name}, your current balance is ${balance}. Expiry date: {expiry_date}. Thank you!')
    forwarding_mobile = db.Column(db.String(50), nullable=True)
    webhook_verify_token = db.Column(db.String(100), nullable=True, default='delta_net_whatsapp_secret')
    auto_reply_enabled = db.Column(db.Boolean, default=True)
    auto_reply_message = db.Column(db.Text, nullable=True,
        default="your message will be redirected to customer services team, they will respond in minutes, thank you.\n\nسيتم تحويل رسالتك الى قسم خدمة الزبائن, يقومون بالرد خلال دقائق, شكرا لكم")
    # Daily keep-alive so forwarding_mobile has an open 24h WhatsApp session for the
    # raw text/media forward above to actually deliver -- see send_daily_whatsapp_keepalive
    # and docs/superpowers/specs/2026-08-12-whatsapp-forwarding-keepalive.md. The reply that
    # actually opens the session comes from an auto-reply configured on forwarding_mobile's
    # own device, outside this app -- this template send is only the prompt for that.
    template_forward_keepalive = db.Column(db.String(200), nullable=True, default='daily_checkin')
    last_forwarding_keepalive_sent_at = db.Column(db.DateTime, nullable=True)
    # How the number was connected -- see specs/001-whatsapp-auto-connect/data-model.md.
    # 'manual' = tenant's own Meta app + pasted credentials (app_id/app_secret set);
    # 'coexistence' / 'embedded' = Embedded Signup through the platform Meta app
    # (app_id/app_secret NULL, resolved by wa_connect.wa_app_identity).
    connection_method = db.Column(db.String(20), nullable=False, default='manual', server_default='manual')
    # 'connected' | 'needs_attention' | 'disconnected'
    connection_status = db.Column(db.String(20), nullable=False, default='disconnected', server_default='disconnected')
    status_reason = db.Column(db.String(300), nullable=True)
    meta_business_id = db.Column(db.String(64), nullable=True)
    meta_business_name = db.Column(db.String(200), nullable=True)
    display_phone_number = db.Column(db.String(32), nullable=True)
    verified_name = db.Column(db.String(200), nullable=True)
    quality_rating = db.Column(db.String(16), nullable=True)
    messaging_limit_tier = db.Column(db.String(32), nullable=True)
    payment_method_status = db.Column(db.String(16), nullable=True)  # present | missing | unknown
    registration_pin = db.Column(EncryptedString, nullable=True)     # 'embedded' method only
    token_obtained_at = db.Column(db.DateTime, nullable=True)
    connected_at = db.Column(db.DateTime, nullable=True)
    connected_by_user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    last_health_check_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    connected_by = db.relationship('User', foreign_keys=[connected_by_user_id])

    def connection_view(self):
        """Connection summary safe to send to the browser: never a token,
        secret or PIN (contracts/http-api.md ConnectionView)."""
        def _iso(dt):
            return dt.strftime('%Y-%m-%dT%H:%M:%SZ') if dt else None
        return {
            'method': self.connection_method or 'manual',
            'status': self.connection_status or 'disconnected',
            'status_reason': self.status_reason,
            'display_phone_number': self.display_phone_number,
            'verified_name': self.verified_name,
            'meta_business_name': self.meta_business_name,
            'quality_rating': self.quality_rating,
            'messaging_limit_tier': self.messaging_limit_tier,
            'payment_method_status': self.payment_method_status,
            'connected_at': _iso(self.connected_at),
            'connected_by': self.connected_by.username if self.connected_by else None,
            'last_health_check_at': _iso(self.last_health_check_at),
        }

    def to_dict(self):
        # Automatic connections hold a platform-issued token the tenant never
        # sees or edits; only manual tenants get their own credentials back.
        manual = (self.connection_method or 'manual') == 'manual'
        return {
            'id': self.id,
            'mode': self.mode,
            'enabled': self.enabled,
            'phone_number_id': self.phone_number_id or '',
            'business_account_id': self.business_account_id or '',
            'app_id': (self.app_id or '') if manual else '',
            'app_secret': (self.app_secret or '') if manual else '',
            'access_token': (self.access_token or '') if manual else '',
            'api_version': self.api_version or 'v19.0',
            'template_payment_paid': self.template_payment_paid or 'payment_confirmation',
            'template_subscription_created': self.template_subscription_created or 'subscription_created',
            'template_subscription_renewed': self.template_subscription_renewed or 'subscription_renewal',
            'template_payment_reminder': self.template_payment_reminder or 'payment_reminder',
            'template_current_balance': self.template_current_balance or 'current_balance',
            'template_forward_alert': self.template_forward_alert or 'customer_reply_alert',
            'template_bulk_outage': self.template_bulk_outage or 'outage_alert',
            'template_bulk_maintenance': self.template_bulk_maintenance or 'maintenance_alert',
            'template_bulk_feature': self.template_bulk_feature or 'feature_update',
            'template_bulk_offer': self.template_bulk_offer or 'special_offer',
            'template_payment_link': self.template_payment_link or 'payment_link',
            'template_reseller_credit_added': self.template_reseller_credit_added or 'reseller_credit_added',
            'template_reseller_discount_applied': self.template_reseller_discount_applied or 'reseller_discount_applied',
            'template_reseller_customer_renewed': self.template_reseller_customer_renewed or 'reseller_customer_renewed',
            'template_reseller_payment_collected': self.template_reseller_payment_collected or 'reseller_payment_collected',
            'template_language': self.template_language or 'en',
            'deeplink_msg_payment': self.deeplink_msg_payment or 'Dear {customer_name}, your payment of ${amount} has been received. Thank you!',
            'deeplink_msg_renewal': self.deeplink_msg_renewal or 'Dear {customer_name}, your subscription has been renewed until {expiry_date}. Thank you!',
            'deeplink_msg_payment_link': self.deeplink_msg_payment_link or 'Hi {customer_name}, here is your payment link: {pay_url}',
            'deeplink_msg_payment_reminder': self.deeplink_msg_payment_reminder or 'Dear {customer_name}, this is a friendly reminder that your subscription payment is due. Balance: ${balance}. Thank you!',
            'deeplink_msg_current_balance': self.deeplink_msg_current_balance or 'Dear {customer_name}, your current balance is ${balance}. Expiry date: {expiry_date}. Thank you!',
            'forwarding_mobile': self.forwarding_mobile or '',
            'webhook_verify_token': self.webhook_verify_token or 'delta_net_whatsapp_secret',
            'auto_reply_enabled': True if self.auto_reply_enabled is None else self.auto_reply_enabled,
            'auto_reply_message': self.auto_reply_message or "your message will be redirected to customer services team, they will respond in minutes, thank you.\n\nسيتم تحويل رسالتك الى قسم خدمة الزبائن, يقومون بالرد خلال دقائق, شكرا لكم",
            'template_forward_keepalive': self.template_forward_keepalive or 'daily_checkin',
            'last_forwarding_keepalive_sent_at': self.last_forwarding_keepalive_sent_at.strftime('%Y-%m-%d %H:%M:%S') if self.last_forwarding_keepalive_sent_at else None,
        }

class WhatsAppTemplate(db.Model):
    """Local cache of a tenant's Meta WhatsApp message templates. Meta is the
    source of truth; this table exists for fast list rendering and as the
    target of the message_template_status_update webhook. Reconciled against
    Meta's live GET on manual refresh (POST /api/whatsapp/templates/sync).
    See docs/superpowers/specs/2026-08-28-whatsapp-template-management-design.md."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    language = db.Column(db.String(10), nullable=False)
    category = db.Column(db.String(20), nullable=False)  # 'MARKETING' | 'UTILITY'
    status = db.Column(db.String(20), nullable=False, default='PENDING')  # PENDING, APPROVED, REJECTED, PAUSED, DISABLED
    rejected_reason = db.Column(db.String(500), nullable=True)
    components = db.Column(db.JSON, nullable=False)
    meta_template_id = db.Column(db.String(64), nullable=True, index=True)
    # Set when created from the standard catalog (wa_standard_templates.py).
    # param_map lists the semantic variable key for {{1}}..{{n}} in the body;
    # NULL means the legacy fixed parameter order.
    standard_key = db.Column(db.String(40), nullable=True)
    param_map = db.Column(db.JSON, nullable=True)
    # A new wording waiting for Meta's approval; it then replaces the template
    # in use for standard_key (wa_messages.apply_status).
    activate_when_approved = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'language': self.language,
            'category': self.category,
            'status': self.status,
            'rejected_reason': self.rejected_reason,
            'components': self.components,
            'meta_template_id': self.meta_template_id,
            'standard_key': self.standard_key,
            'param_map': self.param_map,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M:%S') if self.updated_at else None,
        }

class WhatsAppConnectionEvent(db.Model):
    """Append-only audit of WhatsApp connect / reconnect / disconnect and
    health-status changes (FR-023). Written via wa_connect.log_event."""
    __tablename__ = 'whatsapp_connection_event'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    # SET NULL: NULL also for webhook / scheduler-originated events.
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    # connect | reconnect | method_change | disconnect | status_change | connect_failed
    event = db.Column(db.String(32), nullable=False)
    method = db.Column(db.String(20), nullable=True)
    from_status = db.Column(db.String(20), nullable=True)
    to_status = db.Column(db.String(20), nullable=True)
    source = db.Column(db.String(20), nullable=False)  # user | webhook | send_error | health_check
    detail = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    user = db.relationship('User', foreign_keys=[user_id])

    def to_dict(self):
        return {
            'id': self.id,
            'event': self.event,
            'method': self.method,
            'from_status': self.from_status,
            'to_status': self.to_status,
            'source': self.source,
            'detail': self.detail,
            'user': self.user.username if self.user else None,
            'created_at': self.created_at.strftime('%Y-%m-%dT%H:%M:%SZ') if self.created_at else None,
        }

class TenantWhishSettings(db.Model):
    """A tenant's own Whish merchant credentials, for accepting payments from
    THEIR customers -- distinct from the platform-wide WHISH_CHANNEL/WHISH_SECRET
    env vars used for Pro-plan billing (see
    docs/superpowers/specs/2026-08-26-whish-self-serve-billing-design.md).
    Mirrors WhatsAppSettings' encrypted-credential pattern. See
    docs/superpowers/specs/2026-08-27-tenant-whish-customer-payments-design.md."""
    __tablename__ = "tenant_whish_settings"
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    whish_channel = db.Column(EncryptedString, nullable=True)  # encrypted at rest
    whish_secret = db.Column(EncryptedString, nullable=True)   # encrypted at rest
    # Shown on the public payment page in place of BusinessSettings.business_name,
    # if a tenant wants a different display name there than internally. NOTE:
    # per Resolved product decision #7 (neutral ServiceBills branding on the
    # public page in v1), this field is captured now but NOT yet rendered
    # anywhere -- see Task 7's public view route for exactly what IS shown.
    display_name_override = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'enabled': self.enabled,
            'whish_channel': self.whish_channel or '',
            'whish_secret': self.whish_secret or '',
            'display_name_override': self.display_name_override or '',
            'configured': bool(self.whish_channel and self.whish_secret),
        }

class ServiceStatus(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False)
    status = db.Column(db.String(50), nullable=False)  # active, suspended, terminated
    last_updated = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    notes = db.Column(db.String(500))

class SupportTicket(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(50), nullable=False)  # open, in_progress, resolved, closed
    priority = db.Column(db.String(20), nullable=False)  # low, medium, high, critical
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    resolved_at = db.Column(db.DateTime)
    in_progress_at = db.Column(db.DateTime)
    in_progress_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    resolved_by_id = db.Column(db.Integer, db.ForeignKey('user.id'))

    in_progress_by = db.relationship('User', foreign_keys=[in_progress_by_id])
    resolved_by = db.relationship('User', foreign_keys=[resolved_by_id])
    logs = db.relationship('TicketLog', backref='ticket', lazy=True, cascade="all, delete-orphan")

class TicketLog(db.Model):
    __table_args__ = (db.Index('ix_ticket_log_ticket_id', 'ticket_id'),)
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    ticket_id = db.Column(db.Integer, db.ForeignKey('support_ticket.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    action = db.Column(db.String(50), nullable=False) # e.g. 'created', 'status_changed', 'assigned'
    details = db.Column(db.Text, nullable=True)
    timestamp = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    user = db.relationship('User', foreign_keys=[user_id])

DEFAULT_PUSH_TOPICS = ('tickets', 'whatsapp_inbox', 'network')


class PushSubscription(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    subscription_info = db.Column(db.Text, nullable=False) # JSON
    # JSON list of topics this device wants (see DEFAULT_PUSH_TOPICS). NULL
    # means "all topics" so every pre-existing subscription keeps getting
    # ticket pushes and starts getting inbox pushes.
    topics = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def topic_list(self):
        try:
            value = json.loads(self.topics) if self.topics else None
        except ValueError:
            value = None
        return value if isinstance(value, list) else list(DEFAULT_PUSH_TOPICS)

    def endpoint(self):
        try:
            return (json.loads(self.subscription_info) or {}).get('endpoint')
        except (ValueError, AttributeError):
            return None

class ServiceOutage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=False)
    affected_areas = db.Column(db.String(500), nullable=False)
    start_time = db.Column(db.DateTime, nullable=False)
    end_time = db.Column(db.DateTime)
    status = db.Column(db.String(50), nullable=False)  # active, resolved
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

class CustomerFeedback(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False)
    rating = db.Column(db.Integer, nullable=False)  # 1-5
    comment = db.Column(db.Text)
    category = db.Column(db.String(50), nullable=False)  # service, support, billing, other
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

class PaymentReminder(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False)
    payment_id = db.Column(db.Integer, db.ForeignKey('payment.id'), nullable=False)
    reminder_date = db.Column(db.DateTime, nullable=False)
    status = db.Column(db.String(50), nullable=False)  # pending, sent, paid
    sent_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class UpgradeRequest(db.Model):
    """A tenant's 'contact us to upgrade' request (manual/offline payment path)."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    requested_plan = db.Column(db.String(20), nullable=False, default='pro')
    contact_name = db.Column(db.String(200))
    contact_email = db.Column(db.String(200))
    contact_phone = db.Column(db.String(50))
    message = db.Column(db.Text)
    status = db.Column(db.String(20), nullable=False, default='pending')  # pending, handled
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id, 'tenant_id': self.tenant_id, 'requested_plan': self.requested_plan,
            'contact_name': self.contact_name, 'contact_email': self.contact_email,
            'contact_phone': self.contact_phone, 'message': self.message,
            'status': self.status,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
        }


def _mask_secret_key(key):
    """Never echo a raw secret (e.g. a tenant's Gemini API key) back to a
    client. Returns '' when unset, otherwise the first 6 and last 4
    characters with the middle elided so the owner can recognize which key
    is on file without the full value ever leaving the server."""
    if not key:
        return ''
    key = str(key)
    if len(key) <= 10:
        return '***'
    return f"{key[:6]}...{key[-4:]}"


class CSAgentSettings(db.Model):
    """Tenant-scoped settings for Customer Service AI Agent."""
    __tablename__ = "cs_agent_settings"
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, unique=True, index=True)
    elevenlabs_agent_id = db.Column(db.String(100), nullable=True)
    elevenlabs_api_key = db.Column(EncryptedString, nullable=True)   # tenant's own key; encrypted at rest
    admin_mobile_number = db.Column(db.String(50), nullable=True)
    gemini_api_key = db.Column(EncryptedString, nullable=True)   # tenant's own free-tier key; encrypted at rest
    gemini_model = db.Column(db.String(50), nullable=True)       # optional override; None -> default Flash/Flash-Lite chain
    # SHA-256 of this tenant's ElevenLabs tool-webhook secret (shown once at
    # generation, never stored raw); the tool endpoints derive the tenant from it.
    tool_secret_hash = db.Column(db.String(64), nullable=True, unique=True, index=True)
    tool_secret_created_at = db.Column(db.DateTime, nullable=True)
    tool_secret_hint = db.Column(db.String(20), nullable=True)  # _mask_secret_key() form, for the UI chip
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'tenant_id': self.tenant_id,
            'elevenlabs_agent_id': self.elevenlabs_agent_id or '',
            'elevenlabs_api_key': _mask_secret_key(self.elevenlabs_api_key),
            'admin_mobile_number': self.admin_mobile_number or '',
            # Never the raw key -- see _mask_secret_key. has_gemini_key (added
            # by the /api/cs-agent/config endpoint) is what callers should use
            # to check "is one configured".
            'gemini_api_key': _mask_secret_key(self.gemini_api_key),
            'gemini_model': self.gemini_model or '',
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M:%S') if self.updated_at else None,
        }


class CSAgentSession(db.Model):
    """Tracks a customer service agent session across phone, web test, or WhatsApp."""
    __tablename__ = "cs_agent_session"
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    channel = db.Column(db.String(20), nullable=False, default='phone')  # 'phone', 'web_test', 'whatsapp'
    caller_identifier = db.Column(db.String(50), nullable=True, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=True, index=True)
    state = db.Column(db.String(20), nullable=False, default='active')  # 'active', 'escalated', 'closed'
    metadata_json = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_active_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'tenant_id': self.tenant_id,
            'channel': self.channel,
            'caller_identifier': self.caller_identifier,
            'customer_id': self.customer_id,
            'state': self.state,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
            'last_active_at': self.last_active_at.strftime('%Y-%m-%d %H:%M:%S') if self.last_active_at else None,
        }


class CSAgentMessageLog(db.Model):
    """Audit and transcript log for customer service agent interactions."""
    __tablename__ = "cs_agent_message_log"
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    session_id = db.Column(db.Integer, db.ForeignKey('cs_agent_session.id'), nullable=True, index=True)
    direction = db.Column(db.String(5), nullable=False, default='in')  # 'in' | 'out'
    tool_name = db.Column(db.String(50), nullable=True)
    tool_input = db.Column(db.JSON, nullable=True)
    tool_output = db.Column(db.JSON, nullable=True)
    transcript = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'tenant_id': self.tenant_id,
            'session_id': self.session_id,
            'direction': self.direction,
            'tool_name': self.tool_name,
            'tool_input': self.tool_input,
            'tool_output': self.tool_output,
            'transcript': self.transcript,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
        }


class WhatsAppCampaign(db.Model):
    """One bulk send from Messaging (customer notification or custom-number
    marketing template). Sent in the background, one recipient row at a time,
    so the page can close and one failed number never stops the rest."""
    __tablename__ = "whatsapp_campaign"
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False)  # 'customers' | 'custom_list'
    title = db.Column(db.String(200), nullable=False)
    params = db.Column(db.JSON, nullable=True)  # what to send: template, variables, audience...
    # queued -> running -> completed | cancelled
    status = db.Column(db.String(20), nullable=False, default='queued', index=True)
    total = db.Column(db.Integer, nullable=False, default=0)
    created_by = db.Column(db.String(80), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)
    # Touched by the sender after every recipient; a 'running' campaign whose
    # heartbeat is old lost its worker (restart/deploy) and gets resumed.
    heartbeat_at = db.Column(db.DateTime, nullable=True)


class WhatsAppCampaignRecipient(db.Model):
    __tablename__ = "whatsapp_campaign_recipient"
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey('whatsapp_campaign.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, nullable=True)  # set for customer campaigns
    name = db.Column(db.String(200), nullable=True)
    phone = db.Column(db.String(40), nullable=True)
    # pending -> sending -> sent | failed | skipped | cancelled
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    # Meta's later receipt for an accepted message: sent | delivered | read | failed
    delivery_status = db.Column(db.String(20), nullable=True)
    wa_message_id = db.Column(db.String(128), nullable=True, index=True)
    error = db.Column(db.Text, nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)


class CSAgentKnowledgeEntry(db.Model):
    """Tenant-curated question/answer pairs the Gemini brain draws on for that
    tenant's recurring questions. Only admin-added or admin-approved entries
    land here -- never raw, unreviewed conversation logs (see
    docs/superpowers/specs/2026-09-16-cs-agent-gemini-brain-design.md)."""
    __tablename__ = "cs_agent_knowledge_entry"
    __table_args__ = (
        db.Index('ix_cs_agent_knowledge_entry_tenant_active', 'tenant_id', 'is_active'),
    )
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    question_text = db.Column(db.Text, nullable=False)
    answer_text = db.Column(db.Text, nullable=False)
    source = db.Column(db.String(20), nullable=False, default='manual')  # 'manual' | 'conversation_log'
    source_log_id = db.Column(db.Integer, db.ForeignKey('cs_agent_message_log.id'), nullable=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    def to_dict(self):
        return {
            'id': self.id,
            'tenant_id': self.tenant_id,
            'question_text': self.question_text,
            'answer_text': self.answer_text,
            'source': self.source,
            'source_log_id': self.source_log_id,
            'created_by_id': self.created_by_id,
            'is_active': self.is_active,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M:%S') if self.updated_at else None,
        }


def _utc_stamp(dt):
    return dt.strftime('%Y-%m-%d %H:%M:%S') if dt else None


def _iso_utc(dt):
    """ISO-8601 with an explicit 'Z', so `new Date(...)` reads it as UTC."""
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ') if dt else None


class McpClient(db.Model):
    """An AI app (Claude, ChatGPT, ...) registered through OAuth dynamic client
    registration for the MCP connector. Not tenant-scoped: one registration is
    shared by every tenant whose staff connect that app. See
    docs/superpowers/specs/2026-10-21-mcp-connector-design.md."""
    __tablename__ = 'mcp_client'
    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.String(64), unique=True, nullable=False, index=True)
    client_name = db.Column(db.String(200), nullable=False)
    redirect_uris = db.Column(db.JSON, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class McpGrant(db.Model):
    """One user's consent for one AI app on their tenant. Holds the pending
    auth code, then the current access/refresh token pair -- SHA-256 hashes
    only, never the tokens themselves. Every refresh hash a grant rotates away
    from is kept in McpRotatedRefresh so a replayed (already-rotated) refresh
    token can be detected and the whole grant revoked."""
    __tablename__ = 'mcp_grant'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    client_id = db.Column(db.String(64), nullable=False, index=True)
    scope = db.Column(db.String(100), nullable=False, default='read')
    resource = db.Column(db.String(300), nullable=True)
    code_hash = db.Column(db.String(64), nullable=True, unique=True, index=True)
    code_challenge = db.Column(db.String(128), nullable=True)
    redirect_uri = db.Column(db.String(500), nullable=True)
    code_expires_at = db.Column(db.DateTime, nullable=True)
    code_used_at = db.Column(db.DateTime, nullable=True)
    access_token_hash = db.Column(db.String(64), nullable=True, unique=True, index=True)
    access_expires_at = db.Column(db.DateTime, nullable=True)
    refresh_token_hash = db.Column(db.String(64), nullable=True, unique=True, index=True)
    refresh_expires_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_used_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)
    user = db.relationship('User')

    def to_dict(self, client_name=None):
        def z(dt):
            return dt.strftime('%Y-%m-%dT%H:%M:%SZ') if dt else None
        return {'id': self.id, 'client_id': self.client_id, 'client_name': client_name,
                'username': self.user.username if self.user else None,
                'role': self.user.role if self.user else None,
                'created_at': z(self.created_at), 'last_used_at': z(self.last_used_at)}


class McpRotatedRefresh(db.Model):
    """Every refresh-token hash a grant has rotated away from. Presenting any
    of them again means the token leaked, so the grant is revoked. tenant_id
    is copied from the grant so the row follows the tenant lifecycle."""
    __tablename__ = 'mcp_rotated_refresh'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    grant_id = db.Column(db.Integer, db.ForeignKey('mcp_grant.id'), nullable=False, index=True)
    token_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class McpToolCall(db.Model):
    """Audit row for every MCP tools/call (success or failure)."""
    __tablename__ = 'mcp_tool_call'
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    grant_id = db.Column(db.Integer, db.ForeignKey('mcp_grant.id'), nullable=False, index=True)
    tool = db.Column(db.String(64), nullable=False)
    args_summary = db.Column(db.String(500), nullable=True)
    ok = db.Column(db.Boolean, nullable=False, default=True)
    error = db.Column(db.String(300), nullable=True)
    duration_ms = db.Column(db.Integer, nullable=True)
    wrote = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)


class WhatsAppConversation(db.Model):
    """One WhatsApp chat (tenant x customer phone) for the admin inbox -- see
    docs/superpowers/specs/2026-09-23-whatsapp-inbox-design.md."""
    __tablename__ = 'whatsapp_conversation'
    __table_args__ = (
        db.UniqueConstraint('tenant_id', 'wa_phone', name='uq_whatsapp_conversation_tenant_phone'),
    )
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    wa_phone = db.Column(db.String(20), nullable=False)
    # SET NULL: deleting a customer must unlink, not block on, their chat.
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id', ondelete='SET NULL'), nullable=True)
    contact_name = db.Column(db.String(120), nullable=True)
    needs_attention = db.Column(db.Boolean, nullable=False, default=False, index=True)
    attention_reason = db.Column(db.String(30), nullable=True)
    attention_since = db.Column(db.DateTime, nullable=True)
    ai_paused = db.Column(db.Boolean, nullable=False, default=False)
    ai_paused_at = db.Column(db.DateTime, nullable=True)
    last_admin_reply_at = db.Column(db.DateTime, nullable=True)
    last_inbound_at = db.Column(db.DateTime, nullable=True)
    last_message_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)
    last_message_preview = db.Column(db.String(200), nullable=True)
    unread_count = db.Column(db.Integer, nullable=False, default=0)
    last_push_at = db.Column(db.DateTime, nullable=True)

    customer = db.relationship('Customer', foreign_keys=[customer_id])

    def to_dict(self):
        window_expires = self.last_inbound_at + timedelta(hours=24) if self.last_inbound_at else None
        return {
            'id': self.id,
            'wa_phone': self.wa_phone,
            'contact_name': self.contact_name,
            'customer_id': self.customer_id,
            'customer_name': self.customer.name if self.customer else None,
            'needs_attention': bool(self.needs_attention),
            'attention_reason': self.attention_reason,
            'attention_since': _utc_stamp(self.attention_since),
            'ai_paused': bool(self.ai_paused),
            'last_inbound_at': _utc_stamp(self.last_inbound_at),
            'window_expires_at': _utc_stamp(window_expires),
            'last_message_at': _utc_stamp(self.last_message_at),
            'last_message_preview': self.last_message_preview,
            'unread_count': self.unread_count or 0,
        }


class WhatsAppMessage(db.Model):
    """One inbound or outbound WhatsApp message in an inbox conversation."""
    __tablename__ = 'whatsapp_message'
    __table_args__ = (
        db.UniqueConstraint('tenant_id', 'wa_message_id', name='uq_whatsapp_message_tenant_wamid'),
    )
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    conversation_id = db.Column(db.Integer, db.ForeignKey('whatsapp_conversation.id'), nullable=False, index=True)
    direction = db.Column(db.String(3), nullable=False)          # 'in' | 'out'
    sender = db.Column(db.String(10), nullable=False)            # 'customer' | 'ai' | 'admin' | 'system' | 'phone' (coexistence echo)
    # SET NULL: deleting a staff account keeps the messages they sent.
    sent_by_user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='SET NULL'), nullable=True)
    msg_type = db.Column(db.String(20), nullable=False)
    text = db.Column(db.Text, nullable=True)
    transcript = db.Column(db.Text, nullable=True)
    wa_message_id = db.Column(db.String(128), nullable=True)
    reply_to_wa_message_id = db.Column(db.String(128), nullable=True)
    reaction_emoji = db.Column(db.String(16), nullable=True)
    reaction_target_wa_id = db.Column(db.String(128), nullable=True)
    wa_media_id = db.Column(db.String(128), nullable=True)
    media_key = db.Column(db.String(300), nullable=True)
    media_playback_key = db.Column(db.String(300), nullable=True)
    media_mime = db.Column(db.String(80), nullable=True)
    media_status = db.Column(db.String(10), nullable=False, default='none')
    status = db.Column(db.String(12), nullable=False, default='received')
    error_code = db.Column(db.String(20), nullable=True)
    error_message = db.Column(db.String(300), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    sent_by = db.relationship('User', foreign_keys=[sent_by_user_id])

    def to_dict(self):
        return {
            'id': self.id,
            'direction': self.direction,
            'sender': self.sender,
            'sent_by': self.sent_by.username if self.sent_by else None,
            'msg_type': self.msg_type,
            'text': self.text,
            'transcript': self.transcript,
            'wa_message_id': self.wa_message_id,
            'reply_to_wa_message_id': self.reply_to_wa_message_id,
            'reaction_emoji': self.reaction_emoji,
            'reaction_target_wa_id': self.reaction_target_wa_id,
            'media_status': self.media_status,
            'media_mime': self.media_mime,
            'has_playback': bool(self.media_playback_key),
            'status': self.status,
            'error_code': self.error_code,
            'error_message': self.error_message,
            'created_at': _utc_stamp(self.created_at),
        }


class BillingPaymentAttempt(db.Model):
    """One Whish checkout attempt for a Pro-plan payment. Whish's API has no
    subscription/order object to query later -- this table is our own record
    of what a payment was for, looked up by whish_external_id when Whish's
    success/failure callback lands. See
    docs/superpowers/specs/2026-08-26-whish-self-serve-billing-design.md."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    billing_cycle = db.Column(db.String(10), nullable=False)  # 'monthly' or 'yearly'
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    currency = db.Column(db.String(3), nullable=False, default='USD')
    whish_external_id = db.Column(db.String(64), unique=True, nullable=False, index=True)
    callback_token = db.Column(db.String(64), nullable=False)
    status = db.Column(db.String(10), nullable=False, default='pending')  # pending, succeeded, failed, expired
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime, nullable=True)


class PlatformPayment(db.Model):
    """A Pro-plan payment the platform operator received outside Whish (bank
    transfer, cash, ...) and recorded while granting/extending Pro. Listed next
    to BillingPaymentAttempt rows on the super-admin Billing tab."""
    __tablename__ = "platform_payment"
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    amount = db.Column(db.Numeric(18, 4, asdecimal=False), nullable=False)
    currency = db.Column(db.String(3), nullable=False, default='USD')
    method = db.Column(db.String(20), nullable=False)  # see PLATFORM_PAYMENT_METHODS
    period = db.Column(db.String(20), nullable=True)   # grant duration it paid for, e.g. '1_month'
    note = db.Column(db.String(200), nullable=True)
    recorded_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


PLATFORM_PAYMENT_METHODS = ('transfer', 'cash', 'whish_direct', 'other')


class Currency(db.Model):
    """Reference table of currencies this deployment knows about -- NOT
    tenant-scoped (shared, like plans.PLANS). Seeded with USD/LBP by the
    migration; adding a third currency is a data insert, not a schema
    change. See docs/superpowers/specs/2026-08-27-multi-currency-accounting-design.md."""
    code = db.Column(db.String(3), primary_key=True)  # ISO 4217
    name = db.Column(db.String(50), nullable=False)
    decimal_places = db.Column(db.Integer, nullable=False, default=2)
    active = db.Column(db.Boolean, nullable=False, default=True)

    def to_dict(self):
        return {'code': self.code, 'name': self.name,
                'decimal_places': self.decimal_places, 'active': self.active}


class ExchangeRate(db.Model):
    """A tenant-entered FX rate, effective from a point in time until superseded
    by a later one. Historical Payment rows never re-read this table after
    creation (see Payment.fx_rate_to_reporting) -- this table is consulted only
    at payment-creation time (to pick the rate to lock) and for live (not
    historical) conversions. See
    docs/superpowers/specs/2026-08-27-multi-currency-accounting-design.md."""
    id = db.Column(db.Integer, primary_key=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenant.id'), nullable=False, index=True)
    from_currency = db.Column(db.String(3), db.ForeignKey('currency.code'), nullable=False)
    to_currency = db.Column(db.String(3), db.ForeignKey('currency.code'), nullable=False)
    rate = db.Column(db.Numeric(18, 8), nullable=False)  # 1 unit of from_currency = `rate` units of to_currency
    effective_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    source = db.Column(db.String(20), nullable=False, default='manual')  # 'manual' today; reserved for a future API source
    created_by_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        db.Index('ix_exchange_rate_tenant_pair_effective', 'tenant_id', 'from_currency', 'to_currency', 'effective_at'),
    )

    def to_dict(self):
        return {
            'id': self.id, 'from_currency': self.from_currency, 'to_currency': self.to_currency,
            'rate': float(self.rate), 'effective_at': self.effective_at.strftime('%Y-%m-%d %H:%M:%S'),
            'source': self.source, 'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S'),
        }


# --- Tenant write scoping (defense in depth) ---------------------------------
# Every tenant-owned model. New rows of these get tenant_id stamped from the
# request's JWT tenant automatically at flush time, so a bare `Model(...)` create
# inside a request is tenant-correct even if the author forgot new_for_tenant().
# Outside a request (scheduler/webhook) there is no tenant in context, so callers
# MUST set tenant_id explicitly; an unset tenant_id then fails loudly (NOT NULL).
TENANT_OWNED_MODELS = (
    Reseller, ResellerPayment, Customer, SubscriptionPlan, Sector, Supplier,
    SupplierPayment, ExpenseCategory, Expense, Payment, GeneratedReceipt,
    AddonPurchase, BusinessSettings, WhatsAppSettings, WhatsAppTemplate, TenantWhishSettings,
    ServiceStatus, SupportTicket, TicketLog, PushSubscription, ServiceOutage,
    CustomerFeedback, PaymentReminder, UpgradeRequest, BillingPaymentAttempt,
    Employee, SalaryCharge, SalaryPayment,
    MonthlyProfitEstimate,
    UpstreamProvider, UpstreamProviderPayment,
    ExchangeRate, NetworkDevice, NetworkAgent, NetworkAgentJob, NetworkWriteAudit,
    CustomerPaymentLink, CustomerWhishPaymentAttempt, NetworkNode,
    WhatsAppConversation, WhatsAppMessage, BalanceLog, AuditLog, WhatsAppConnectionEvent,
    McpGrant, McpRotatedRefresh, McpToolCall,
    UpstreamRead, UpstreamSubscriber, UpstreamPlanLink,
)

from sqlalchemy import event as _sa_event


@_sa_event.listens_for(db.session, "before_flush")
def _stamp_tenant_id(session, flush_context, instances):
    try:
        tid = current_tenant_id()
    except Exception:
        return  # no tenant in context (public route, scheduler, webhook) -> caller sets it
    for obj in session.new:
        if isinstance(obj, TENANT_OWNED_MODELS) and getattr(obj, "tenant_id", None) is None:
            obj.tenant_id = tid


@_sa_event.listens_for(db.session, "before_flush")
def _stale_customer_payment_links_on_payment_mutation(session, flush_context, instances):
    """If a Payment this session is about to update has amount/paid/is_refund/
    reverted_at changed, and it has a still-pending CustomerPaymentLink, mark
    that link 'stale' in the same flush -- see the spec's Data model section
    ("Link invalidation on Payment mutation"). Only inspects session.dirty
    (updates), not session.deleted -- a Payment being deleted outright is
    handled by the ORM's normal FK behavior for existing links and by this
    app's existing tenant-delete cascade, not by this listener.

    Deliberately filters on link.status in Python, NOT `status='pending'` in
    the SQL query: this listener runs mid-flush, before any pending UPDATE
    (including one this same flush is about to make to the link itself, e.g.
    Task 9's success callback setting link.status='succeeded' right before
    its own commit) has reached the database -- a SQL-side filter would still
    see the OLD, not-yet-flushed 'pending' value and wrongly clobber that
    legitimate transition back to 'stale'. Reading link.status in Python
    picks up any in-memory change already made earlier in this same flush."""
    watched_fields = ('amount', 'paid', 'is_refund', 'reverted_at')
    for obj in session.dirty:
        if not isinstance(obj, Payment):
            continue
        state = db.inspect(obj)
        if not any(state.attrs[f].history.has_changes() for f in watched_fields):
            continue
        links = CustomerPaymentLink.query.filter_by(payment_id=obj.id).all()
        for link in links:
            if link.status == 'pending':
                link.status = 'stale'


_RESELLER_ENTRY_LABELS = {
    'credit_added': 'Credit added',
    'payment_received': 'Payment received',
    'payment_collected': 'Payment collected',
    'discount_applied': 'Discount applied',
}


def _note_balance_reason(obj, reason):
    """Tell _log_balance_changes why obj's balance is about to move. Needed
    where the reason can't be read off the flush itself -- e.g. supplier
    paths, where an autoflushing query often separates the ledger row from
    the balance change."""
    obj.__dict__['_balance_reason'] = reason


def _customer_entry_label(p, change):
    """How one Payment row in this flush moved its customer's balance."""
    when = p.date.strftime('%Y-%m-%d') if p.date else ''
    if change == 'deleted':
        return f"Bill deleted ({when})"
    if change == 'new':
        if p.is_refund:
            return 'Refund'
        if p.pre_payment and p.paid:
            return 'Payment received via Whish (credit)' if p.collected_via == 'whish' else 'Payment received (credit)'
        if not p.paid:
            return f"Bill: {p.reason} ({when})" if p.reason else f"Subscription bill ({when})"
        return 'Payment received'
    # dirty: only rows whose paid state flipped moved the balance
    paid_hist = db.inspect(p).attrs.paid.history
    if not paid_hist.has_changes():
        return None
    if not p.paid:
        if p.is_refund:
            return f"Refund reverted ({when})"
        return f"Payment reverted (bill of {when})"
    if p.is_gratis:
        return f"Bill forgiven (gratis, {when})"
    if p.settled_from_credit:
        return f"Bill of {when} settled from credit"
    if p.collected_via == 'whish':
        return f"Paid via Whish (bill of {when})"
    return f"Payment received for bill of {when}"


def _ledger_index(session):
    """Reason parts per balance owner, from the ledger rows this flush adds,
    changes or removes, accumulated across every flush of the transaction in
    session.info: an autoflush (any query) often writes the ledger row one
    flush before the balance change it explains. Consumed per owner when its
    balance change is logged; dropped on commit/rollback. One pass per flush,
    so a scheduler flush touching thousands of customers stays linear."""
    index = session.info.setdefault('_ledger_pending', {})

    def add(key, label):
        if label:
            index.setdefault(key, []).append(label)

    for p in session.new:
        if isinstance(p, ResellerPayment):
            label = _RESELLER_ENTRY_LABELS.get(p.type, p.type)
            same = (p.description or '').strip().lower() in ('', label.lower())
            text = label if same else f"{label}: {p.description}"
            add(('r', p.reseller_id), text)
            if p.reseller is not None:
                add(('r', id(p.reseller)), text)
        elif isinstance(p, Payment):
            key = ('c', p.customer_id) if p.customer_id is not None else ('c', id(p.customer))
            add(key, _customer_entry_label(p, 'new'))
    for p in session.dirty:
        if isinstance(p, Payment):
            add(('c', p.customer_id), _customer_entry_label(p, 'dirty'))
    for p in session.deleted:
        if isinstance(p, Payment) and not p.paid:
            add(('c', p.customer_id), _customer_entry_label(p, 'deleted'))
    return index


def _balance_change_reason(session, obj, index):
    """Why obj's balance moved in this flush. An explicit _note_balance_reason
    wins; otherwise it's read off the ledger rows (ResellerPayment / Payment)
    the same flush adds or changes -- every reseller and customer billing path
    writes its ledger row right next to the balance change. Anything else is a
    direct edit (Edit dialog / Set Fixed Credit)."""
    parts = []
    if isinstance(obj, (Reseller, Customer)):
        kind = 'r' if isinstance(obj, Reseller) else 'c'
        parts = index.pop((kind, obj.id), []) + index.pop((kind, id(obj)), [])
    noted = obj.__dict__.pop('_balance_reason', None)
    if noted:
        return noted[:300]
    if parts:
        # A bulk action (e.g. renewing many of one reseller's customers)
        # can put several entries in one flush.
        if len(parts) == 1:
            return parts[0][:300]
        more = '; ...' if len(parts) > 3 else ''
        return f"{len(parts)} entries: {'; '.join(parts[:3])}{more}"[:300]
    if obj in session.new:
        return 'Opening balance'
    return 'Balance edited manually'


@_sa_event.listens_for(db.session, "before_flush")
def _log_balance_changes(session, flush_context, instances):
    """Write a BalanceLog row (before -> after, with the reason) for every
    Reseller/Supplier/Customer whose balance this flush changes."""
    index = _ledger_index(session)
    candidates = [o for o in list(session.new) + list(session.dirty) if isinstance(o, (Reseller, Supplier, Customer))]
    if not candidates:
        return
    who = False
    for obj in candidates:
        if obj in session.new:
            before = 0.0
        else:
            hist = db.inspect(obj).attrs.balance.history
            if not hist.has_changes():
                continue
            if hist.deleted:
                before = hist.deleted[0]
            else:
                # Assigned without ever being loaded (e.g. after an expire):
                # the old value is still the one in the database.
                with session.no_autoflush:
                    before = session.execute(
                        db.select(type(obj).balance).where(type(obj).id == obj.id)).scalar()
        before = float(before or 0)
        after = float(obj.balance or 0)
        if abs(after - before) < 1e-9:
            continue
        if who is False:
            try:
                who = get_jwt_identity()
            except Exception:
                who = None  # scheduler / webhook / no JWT in context
        log = BalanceLog(
            tenant_id=obj.tenant_id if obj.tenant_id is not None else current_tenant_id(),
            balance_before=before,
            balance_after=after,
            reason=_balance_change_reason(session, obj, index),
            changed_by=str(who)[:100] if who else None,
        )
        if isinstance(obj, Reseller):
            log.reseller = obj
        elif isinstance(obj, Supplier):
            log.supplier = obj
        else:
            log.customer = obj
        session.add(log)


_BALANCE_HOLDERS = (Customer, Reseller, Supplier, Employee, UpstreamProvider)
# balance holder -> its party type in the books (ledger.PARTY_ACCOUNT)
_LEDGER_PARTY_TYPES = {Customer: 'customer', Reseller: 'reseller', Supplier: 'supplier',
                       Employee: 'employee', UpstreamProvider: 'upstream'}


def _is_sql_expression(v):
    return hasattr(v, '__clause_element__') or hasattr(v, '_is_clause_element')


@_sa_event.listens_for(db.session, "before_flush")
def _capture_balance_deltas(session, flush_context, instances):
    """Books safety net, part 1: add up each party's stored-balance change in
    this transaction (session.info['ledger_party_delta'], stored-balance
    units), for tenants whose books have started. Registered before
    _balance_changes_as_increments, which turns the plain values this reads
    into SQL expressions. New parties are counted after their flush
    (_capture_new_party_balances), once they have an id."""
    for obj in list(session.dirty):
        party_type = _LEDGER_PARTY_TYPES.get(type(obj))
        if party_type is None:
            continue
        try:
            state = db.inspect(obj)
            hist = state.attrs.balance.history
            if not hist.has_changes() or not hist.added:
                continue
            new = hist.added[0]
            if new is None or _is_sql_expression(new):
                continue
            pk = state.identity[0] if state.identity else None
            if pk is None:
                continue
            with session.no_autoflush:
                tid = obj.tenant_id
                if tid is None or not _books_started(tid):
                    continue
                if hist.deleted:
                    old = hist.deleted[0]
                else:  # overwritten without being read: the row still has the old value
                    old = session.execute(db.select(type(obj).balance).where(type(obj).id == pk)).scalar()
            delta = float(new) - float(old or 0)
            if abs(delta) < 1e-9:
                continue
            deltas = session.info.setdefault('ledger_party_delta', {})
            key = (tid, party_type, pk)
            deltas[key] = round(deltas.get(key, 0.0) + delta, 4)
        except Exception:
            logging.exception("books: could not read a %s balance change", type(obj).__name__)


@_sa_event.listens_for(db.session, "before_flush")
def _balance_changes_as_increments(session, flush_context, instances):
    """Write every balance change as `balance = balance + delta` instead of
    the value this request computed. Two requests moving the same balance at
    once (two cashiers, a payment during the nightly billing run) then both
    count; with a plain SET the later one would overwrite the earlier one's
    change. Registered after _log_balance_changes, which still reads the
    plain numbers. SQLAlchemy expires the attribute after the flush, so the
    next read in this request returns the database's real value."""
    for obj in list(session.dirty):
        if not isinstance(obj, _BALANCE_HOLDERS):
            continue
        hist = db.inspect(obj).attrs.balance.history
        if not hist.has_changes() or not hist.deleted or not hist.added:
            continue  # never loaded (old value unknown) -> keep the plain write
        old, new = hist.deleted[0], hist.added[0]
        if old is None or new is None or hasattr(new, '__clause_element__'):
            continue
        delta = float(new) - float(old)
        if abs(delta) < 1e-9:
            continue
        model = type(obj)
        obj.balance = model.balance + delta


@_sa_event.listens_for(db.session, "after_commit")
@_sa_event.listens_for(db.session, "after_rollback")
def _drop_pending_ledger(session):
    session.info.pop('_ledger_pending', None)


# --- Audit log ---------------------------------------------------------------
from decimal import Decimal as _Decimal
from datetime import date as _date_type

# model -> (entity name, the column holding the amount, (party type, party column))
_AUDITED_MODELS = {
    Payment: ('payment', 'amount', ('customer', 'customer_id')),
    Expense: ('expense', 'amount', None),
    SupplierPayment: ('supplier_payment', 'amount', ('supplier', 'supplier_id')),
    SalaryCharge: ('salary_charge', 'amount', ('employee', 'employee_id')),
    SalaryPayment: ('salary_payment', 'amount', ('employee', 'employee_id')),
    CashEntry: ('cash_entry', 'amount', None),
    AccountTransfer: ('account_transfer', 'amount', None),
    ResellerPayment: ('reseller_payment', 'amount', ('reseller', 'reseller_id')),
    UpstreamProviderPayment: ('upstream_payment', 'amount', ('upstream', 'upstream_provider_id')),
    DayClose: ('day_close', None, None),
}
_AUDIT_SKIP_FIELDS = {'id', 'tenant_id'}


def _audit_value(v):
    """A column value as something JSON can hold."""
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return round(v, 4)
    if isinstance(v, _Decimal):
        return round(float(v), 4)
    if isinstance(v, datetime):
        return v.strftime('%Y-%m-%dT%H:%M:%S')
    if isinstance(v, _date_type):
        return v.isoformat()
    return str(v)


def _audit_row(obj, action):
    """The audit_log row for one object of this flush, or None when nothing
    worth recording changed. Reads only values already loaded (state.dict):
    touching an expired attribute of a deleted row would raise."""
    entity, amount_col, party = _AUDITED_MODELS[type(obj)]
    state = db.inspect(obj)
    loaded = state.dict
    keys = [a.key for a in state.mapper.column_attrs if a.key not in _AUDIT_SKIP_FIELDS]
    if action == 'update':
        changes = {}
        for key in keys:
            hist = state.attrs[key].history
            if not hist.has_changes():
                continue
            old = _audit_value(hist.deleted[0]) if hist.deleted else None
            new = _audit_value(loaded.get(key))
            if old != new:
                changes[key] = [old, new]
        if not changes:
            return None
    else:
        changes = {k: _audit_value(loaded[k]) for k in keys if k in loaded}
    entity_id = loaded.get('id')
    if entity_id is None and state.identity:
        entity_id = state.identity[0]
    party_type, party_id = None, None
    if entity == 'expense':
        # An expense belongs to a supplier, an employee (payroll) or nobody.
        if loaded.get('employee_id') is not None:
            party_type, party_id = 'employee', loaded.get('employee_id')
        elif loaded.get('supplier_id') is not None:
            party_type, party_id = 'supplier', loaded.get('supplier_id')
    elif party:
        party_type, party_id = party[0], loaded.get(party[1])
        if party_id is None:
            party_type = None
    amount = loaded.get(amount_col) if amount_col else None
    return {
        'tenant_id': loaded.get('tenant_id'),
        'entity': entity,
        'entity_id': entity_id,
        'action': action,
        'party_type': party_type,
        'party_id': party_id,
        'amount': float(amount) if amount is not None else None,
        'changes': json.dumps(changes, default=str),
        'created_at': datetime.utcnow(),
    }


def _audit_delete_reason():
    """The reason the caller gave for deleting records in this request
    ('reason' in the JSON body or the query string), if any."""
    if not has_request_context():
        return None
    body = request.get_json(silent=True) if request.is_json else None
    raw = (body or {}).get('reason') if isinstance(body, dict) else None
    raw = raw or request.args.get('reason')
    raw = (str(raw).strip() if raw else '')
    return raw[:300] or None


@_sa_event.listens_for(db.session, "after_flush")
def _write_audit_log(session, flush_context):
    """Record every create / edit / delete of a financial record made by this
    flush. after_flush: new rows have their ids, and the old values of edited
    columns are still readable. Inserted on the same transaction, so the log
    row exists exactly when the change does."""
    groups = (('create', session.new), ('update', session.dirty), ('delete', session.deleted))
    rows = []
    for action, objects in groups:
        for obj in objects:
            if type(obj) not in _AUDITED_MODELS:
                continue
            try:
                row = _audit_row(obj, action)
            except Exception:
                logging.exception("audit log: could not describe a %s %s", type(obj).__name__, action)
                continue
            if row:
                rows.append(row)
    if not rows:
        return
    try:
        who = get_jwt_identity()
    except Exception:
        who = None  # scheduler / webhook / no JWT in context
    reason = _audit_delete_reason() if any(r['action'] == 'delete' for r in rows) else None
    tenant = None
    for row in rows:
        row['changed_by'] = str(who)[:100] if who else None
        row['note'] = reason if row['action'] == 'delete' else None
        if row['tenant_id'] is None:
            if tenant is None:
                tenant = current_tenant_id()
            row['tenant_id'] = tenant
    session.execute(AuditLog.__table__.insert(), rows)


# --- Books (double-entry ledger, roadmap 1C) ---------------------------------
# Spec: docs/superpowers/specs/2026-11-17-ledger-design.md. The pure mapping
# lives in ledger.py; _post_ledger (after_flush) compares what each financial
# record should have contributed with what is already in the books for it and
# posts the difference. Only for tenants whose books have started.
import ledger as _books

_LEDGER_MODELS = {
    Payment: 'payment',
    ResellerPayment: 'reseller_payment',
    UpstreamProviderPayment: 'upstream_payment',
    SupplierPayment: 'supplier_payment',
    Expense: 'expense',
    SalaryCharge: 'salary_charge',
    SalaryPayment: 'salary_payment',
    CashEntry: 'cash_entry',
    AccountTransfer: 'account_transfer',
    DayClose: 'day_close',
}
# Per-transaction caches in session.info; dropped on commit / rollback.
_LEDGER_CACHE_KEYS = ('ledger_started', 'ledger_ctx', 'ledger_accounts', 'ledger_entries',
                      'ledger_party_posted', 'ledger_savepoints', 'ledger_party_delta',
                      'ledger_party_explained', 'ledger_deleting_customers')
# Per-transaction state a rolled-back savepoint must put back as it was.
_LEDGER_SAVEPOINT_KEYS = ('ledger_party_posted', 'ledger_party_delta',
                          'ledger_party_explained', 'ledger_deleting_customers')
_LEDGER_EPS = 0.00005


def _books_started(tenant_id):
    """The tenant's LedgerState, or None when its books have not started.
    One lookup per tenant per transaction."""
    cache = db.session.info.setdefault('ledger_started', {})
    if tenant_id not in cache:
        with db.session.no_autoflush:
            cache[tenant_id] = db.session.get(LedgerState, tenant_id)
    return cache[tenant_id]


def _ledger_context(tenant_id):
    """(local_day(dt, calendar), today) on the record tenant's own calendar --
    never the request's tenant: the Whish callback and the scheduler have none."""
    cache = db.session.info.setdefault('ledger_ctx', {})
    ctx = cache.get(tenant_id)
    if ctx is None:
        with db.session.no_autoflush:
            tz = db.session.execute(
                db.select(BusinessSettings.timezone).where(BusinessSettings.tenant_id == tenant_id)
                .order_by(BusinessSettings.id)).scalars().first()
        settings = SimpleNamespace(timezone=tz)

        def local_day(dt, calendar=False):
            return _local_day(settings, dt, calendar)

        ctx = cache[tenant_id] = (local_day, datetime.now(_zone_for(settings)).date())
    return ctx


def _ledger_account_id(tenant_id, key, name_hint=None):
    """Id of the tenant's account `key`. An `expense:<category id>` account is
    created on first use, named after its category."""
    accounts = db.session.info.setdefault('ledger_accounts', {})
    by_key = accounts.get(tenant_id)
    if by_key is None:
        with db.session.no_autoflush:
            by_key = dict(db.session.execute(
                db.select(LedgerAccount.key, LedgerAccount.id).where(LedgerAccount.tenant_id == tenant_id)).all())
        accounts[tenant_id] = by_key
    if key in by_key:
        return by_key[key]
    if not key.startswith('expense:'):
        raise LookupError(f"books: tenant {tenant_id} has no '{key}' account")
    with db.session.no_autoflush:
        if name_hint is None:
            cat_id = key.split(':', 1)[1]
            if cat_id.isdigit():
                name_hint = db.session.execute(db.select(ExpenseCategory.name).where(
                    ExpenseCategory.id == int(cat_id), ExpenseCategory.tenant_id == tenant_id)).scalar()
            name_hint = name_hint or 'Uncategorised expenses'
        top = db.session.execute(db.select(func.max(LedgerAccount.number)).where(
            LedgerAccount.tenant_id == tenant_id, LedgerAccount.number >= 6000,
            LedgerAccount.number < 7000)).scalar()
        values = dict(tenant_id=tenant_id, key=key, number=(top + 1) if top else 6000,
                      name=str(name_hint)[:120], type='expense', party_type=None)
        if db.engine.dialect.name == 'postgresql':
            from sqlalchemy.dialects.postgresql import insert as _dialect_insert
        else:
            from sqlalchemy.dialects.sqlite import insert as _dialect_insert
        # Two requests may create the same category account at once.
        db.session.execute(_dialect_insert(LedgerAccount.__table__).values(**values)
                           .on_conflict_do_nothing(index_elements=['tenant_id', 'key']))
        by_key[key] = db.session.execute(db.select(LedgerAccount.id).where(
            LedgerAccount.tenant_id == tenant_id, LedgerAccount.key == key)).scalar()
    return by_key[key]


def _ledger_who():
    try:
        who = get_jwt_identity()
    except Exception:
        who = None  # scheduler / webhook / no JWT in context
    return str(who)[:100] if who else None


def _post_line_groups(tenant_id, kind, items, who=None):
    """Write `items` -- [(memo, (source_type, source_id) | None, [Line])] --
    as one JournalEntry per day plus its lines. Within a transaction an entry
    of the same tenant, kind and day is reused, so a bulk run (the nightly
    billing autoflushes once per customer) still books one entry per date.
    Raises ValueError, before writing anything, if a day does not balance."""
    by_day = {}
    for memo, source, lines in items:
        for l in lines:
            by_day.setdefault(l.day, []).append((memo, source, l))
    for day, rows in by_day.items():
        total = sum(l.amount for _, _, l in rows)
        if abs(total) >= _LEDGER_EPS:
            raise ValueError(f"books: {kind} entry for {day} does not balance ({total:+.4f})")
    account_ids = {l.account_key: _ledger_account_id(tenant_id, l.account_key)
                   for rows in by_day.values() for _, _, l in rows}
    session = db.session
    entries = session.info.setdefault('ledger_entries', {})
    posted = session.info.setdefault('ledger_party_posted', {})
    line_rows = []
    now = datetime.utcnow()
    for day in sorted(by_day):
        rows = by_day[day]
        sources = {s for _, s, _ in rows}
        entry = entries.get((tenant_id, kind, day))
        if entry is None:
            base = rows[0][0] or ''
            memo = base if len(sources) == 1 else f"{base} (+{len(sources) - 1} more)"
            result = session.execute(JournalEntry.__table__.insert().values(
                tenant_id=tenant_id, entry_date=day, kind=kind, memo=memo[:300],
                created_by=who, created_at=now))
            entry = entries[(tenant_id, kind, day)] = {
                'id': result.inserted_primary_key[0], 'memo': base, 'sources': set(sources),
                'multi': len(sources) > 1}
        else:
            entry['sources'] |= sources
            if not entry['multi'] and len(entry['sources']) > 1:
                # Inserted earlier in this same transaction: say it now covers more.
                entry['multi'] = True
                session.execute(JournalEntry.__table__.update().where(
                    JournalEntry.__table__.c.id == entry['id']).values(
                    memo=f"{entry['memo']} (+ more)"[:300]))
        for _, source, l in rows:
            amount = round(float(l.amount), 4)
            line_rows.append({
                'tenant_id': tenant_id, 'entry_id': entry['id'],
                'account_id': account_ids[l.account_key],
                'party_type': l.party_type, 'party_id': l.party_id,
                'debit': amount if amount > 0 else 0.0,
                'credit': -amount if amount < 0 else 0.0,
                'source_type': source[0] if source else None,
                'source_id': source[1] if source else None,
                'entry_date': day,
            })
            if l.party_type:
                key = (tenant_id, l.party_type, l.party_id)
                posted[key] = round(posted.get(key, 0.0) + amount, 4)
    if line_rows:
        session.execute(JournalLine.__table__.insert(), line_rows)


def _post_lines(tenant_id, lines, kind, memo, source=None):
    """Post `lines` (ledger.Line) as one entry per day. See _post_line_groups."""
    _post_line_groups(tenant_id, kind, [(memo, source, list(lines))], who=_ledger_who())


def _ledger_memo(kind, d, change, is_event=False):
    """A short description of the record, from its loaded values `d`."""
    def money(v):
        try:
            return f"{float(v):.2f}"
        except (TypeError, ValueError):
            return ''
    if kind == 'payment':
        if d.get('is_refund'):
            text = 'Refund'
        elif d.get('pre_payment'):
            text = 'Payment received'
        elif d.get('reason'):
            text = f"Bill: {d.get('reason')}"
        else:
            text = 'Subscription bill'
    elif kind == 'reseller_payment':
        label = _RESELLER_ENTRY_LABELS.get(d.get('type'), d.get('type') or 'Reseller entry')
        desc = (d.get('description') or '').strip()
        text = label if not desc or desc.lower() == label.lower() else f"{label}: {desc}"
    elif kind == 'upstream_payment':
        text = {'balance_topup': 'Upstream top-up', 'renewal_cost': 'Upstream renewal cost'}.get(
            d.get('type'), 'Upstream entry')
    elif kind == 'supplier_payment':
        text = 'Supplier payment'
    elif kind == 'expense':
        text = f"Expense: {d.get('description') or ''}".strip()
    elif kind == 'salary_charge':
        text = f"Payroll {d.get('type') or 'charge'}"
    elif kind == 'salary_payment':
        text = 'Salary payment'
    elif kind == 'cash_entry':
        text = f"Money put in: {d.get('reason') or ''}".strip()
    elif kind == 'account_transfer':
        text = f"Transfer {d.get('from_account')} -> {d.get('to_account')}"
    elif kind == 'day_close':
        text = f"Day close {d.get('day')}"
    else:
        text = kind
    if change == 'deleted':
        return f"Deleted: {text} ({money(d.get('amount'))})" if d.get('amount') is not None else f"Deleted: {text}"
    if change == 'dirty':
        if is_event and kind == 'payment' and not d.get('is_refund') and not d.get('pre_payment'):
            return f"Bill forgiven (gratis): {text}" if d.get('is_gratis') else f"Payment received: {text}"
        return text if is_event else f"Changed: {text}"
    return text


def _ledger_already(tenant_id, kind, ids):
    """{source_id: ([posted Line], [(account_key, party_type, party_id, amount, day)] start lines)}
    for the non-new records of one kind. Two queries per kind per flush."""
    out = {i: ([], []) for i in ids}
    ids = list(ids)
    with db.session.no_autoflush:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            rows = db.session.execute(
                db.select(JournalLine.source_id, LedgerAccount.key, JournalLine.party_type,
                          JournalLine.party_id, JournalLine.debit, JournalLine.credit,
                          JournalLine.entry_date)
                .join(LedgerAccount, LedgerAccount.id == JournalLine.account_id)
                .where(JournalLine.tenant_id == tenant_id, JournalLine.source_type == kind,
                       JournalLine.source_id.in_(chunk))).all()
            for sid, key, ptype, pid, dr, cr, day in rows:
                out[sid][0].append(_books.Line(key, ptype, pid,
                                               round(float(dr or 0) - float(cr or 0), 4), day))
            rows = db.session.execute(
                db.select(LedgerStartLine.source_id, LedgerStartLine.account_key,
                          LedgerStartLine.party_type, LedgerStartLine.party_id, LedgerStartLine.amount,
                          LedgerStartLine.day)
                .where(LedgerStartLine.tenant_id == tenant_id, LedgerStartLine.source_type == kind,
                       LedgerStartLine.source_id.in_(chunk))).all()
            for sid, key, ptype, pid, amount, day in rows:
                out[sid][1].append((key, ptype, pid, round(float(amount or 0), 4), day))
    return out


def _date_start_lines(start, desired, fallback_day):
    """Starting-point lines as Lines. start_books stores each with the day of
    the line it stands for, which is used as is. A row without a day is given
    the day of the desired line it stands for: the same account/party and
    amount first, else the same account/party, else `fallback_day` -- so an
    unchanged record that predates the books diffs to nothing."""
    free = list(desired)
    out = []
    for key, ptype, pid, amount, day in start:
        if day is not None:
            out.append(_books.Line(key, ptype, pid, amount, day))
            continue
        match = next((l for l in free if (l.account_key, l.party_type, l.party_id) == (key, ptype, pid)
                      and abs(l.amount - amount) < _LEDGER_EPS), None)
        if match is not None:
            free.remove(match)
            day = match.day
        else:
            same = next((l for l in desired if (l.account_key, l.party_type, l.party_id) == (key, ptype, pid)), None)
            day = same.day if same is not None else fallback_day
        out.append(_books.Line(key, ptype, pid, amount, day))
    return out


def _ledger_all_still_desired(already, desired):
    """True when every line already in the books for a record is matched
    one-to-one by a desired line (same account, party, day and amount): the
    change only adds lines (a bill getting paid, even on its own bill day),
    so it is an event; otherwise it changes history and is a correction."""
    free = list(desired)
    for l in already:
        if l.account_key == _books.START_MARKER:
            continue
        match = next((d for d in free if (d.account_key, d.party_type, d.party_id, d.day)
                      == (l.account_key, l.party_type, l.party_id, l.day)
                      and abs(d.amount - l.amount) < _LEDGER_EPS), None)
        if match is None:
            return False
        free.remove(match)
    return True


def _ledger_record_values(obj):
    """The record's loaded column values; a SQL expression among them (e.g. a
    balance rewritten as `balance + delta`) cannot be read as a number here."""
    state = db.inspect(obj)
    d = {}
    for attr in state.mapper.column_attrs:
        if attr.key in state.dict:
            v = state.dict[attr.key]
            if hasattr(v, '__clause_element__') or hasattr(v, '_is_clause_element'):
                raise ValueError(f"books: {attr.key} is a SQL expression, not a value")
            d[attr.key] = v
    return state, d


@_sa_event.listens_for(db.session, "after_flush")
def _post_ledger(session, flush_context):
    """Post the journal lines every financial record change in this flush
    calls for. A record whose lines cannot be worked out gets a LedgerProblem
    row instead, and the user's own change still commits: the lines are
    computed first in plain Python, and only computed values are inserted."""
    work = []
    for change, objects in (('new', session.new), ('dirty', session.dirty), ('deleted', session.deleted)):
        for obj in objects:
            kind = _LEDGER_MODELS.get(type(obj))
            if kind is not None:
                work.append((obj, kind, change))
    if not work:
        return
    todo, problems = [], []
    try:
        _post_ledger_work(work, todo, problems)
    except Exception as e:
        # Never let the books break the user's own change; flag what was
        # pending, keeping the specific errors already collected per record.
        logging.exception("books: posting failed for a flush")
        try:
            now = datetime.utcnow()
            rows = list(problems)
            flagged = {(r['source_type'], r['source_id']) for r in rows}
            rows += [{'tenant_id': tid, 'source_type': kind, 'source_id': oid,
                      'error': f"{type(e).__name__}: {e}"[:2000], 'created_at': now}
                     for _, kind, _, tid, oid in todo if (kind, oid) not in flagged]
            if rows:
                session.execute(LedgerProblem.__table__.insert(), rows)
        except Exception:
            logging.exception("books: could not record the failed postings")


@_sa_event.listens_for(db.session, "before_flush")
def _ledger_load_expired(session, flush_context, instances):
    """A record changed or deleted after a commit has expired attributes, and
    after the flush a deleted row can no longer be read. Load them now, while
    the row is still there, so _post_ledger knows its tenant and values."""
    for obj in list(session.dirty) + list(session.deleted):
        if type(obj) in _LEDGER_MODELS and 'tenant_id' not in db.inspect(obj).dict:
            try:
                obj.tenant_id  # loads every expired column; pending changes are kept
            except Exception:
                logging.exception("books: could not load a %s before flush", type(obj).__name__)


def _ledger_record_tenant(obj, state):
    """The record's tenant: loaded value, else read through the attribute
    (a dirty expired row still exists after its UPDATE), else the request's."""
    tid = state.dict.get('tenant_id')
    if tid is None and obj not in db.session.deleted:
        try:
            with db.session.no_autoflush:
                tid = obj.tenant_id
        except Exception:
            tid = None
    if tid is None:
        try:
            tid = current_tenant_id()
        except Exception:
            tid = None
    return tid


def _post_ledger_work(work, todo, problems):
    session = db.session
    for obj, kind, change in work:
        state = db.inspect(obj)
        oid = state.dict.get('id')
        if oid is None and state.identity:
            oid = state.identity[0]
        tid = _ledger_record_tenant(obj, state)
        if tid is None:
            logging.error("books: %s %s has no readable tenant; not posted", kind, oid)
            continue
        if not _books_started(tid):
            continue
        if state.dict.get('tenant_id') is None:
            # Its values could not be read: flag it instead of skipping it silently.
            problems.append({'tenant_id': tid, 'source_type': kind, 'source_id': oid,
                             'error': 'record values not readable at posting time',
                             'created_at': datetime.utcnow()})
            continue
        if change == 'dirty' and not any(state.attrs[a.key].history.has_changes()
                                         for a in state.mapper.column_attrs):
            continue
        if (change == 'deleted' and kind == 'payment' and state.dict.get('customer_id')
                in session.info.get('ledger_deleting_customers', ())):
            # Cascade of a customer delete: the money stays in the books;
            # _ledger_write_off_customer moves the leftover balance instead.
            continue
        todo.append((obj, kind, change, tid, oid))
    if not todo:
        if problems:
            session.execute(LedgerProblem.__table__.insert(), problems)
            problems.clear()
        return

    # One "already posted" lookup per kind for the changed and deleted records;
    # new records have nothing posted yet.
    wanted = {}
    for obj, kind, change, tid, oid in todo:
        if change != 'new' and oid is not None:
            wanted.setdefault((tid, kind), set()).add(oid)
    already = {}
    for (tid, kind), ids in wanted.items():
        for sid, found in _ledger_already(tid, kind, ids).items():
            already[(tid, kind, sid)] = found

    groups = {}  # (tid, entry kind) -> [(memo, source, lines)]
    for obj, kind, change, tid, oid in todo:
        try:
            state, values = _ledger_record_values(obj)
            local_day, today = _ledger_context(tid)
            if change == 'deleted':
                desired = []
            else:
                desired = _books.desired_lines(kind, obj, local_day)
            posted, start = already.get((tid, kind, oid), ([], []))
            start_lines = _date_start_lines(start, desired, _books_started(tid).start_day) if start else []
            lines = _books.diff_lines(desired, posted + start_lines, today, bool(start))
            if not lines:
                continue
            per_day = {}
            for l in lines:
                per_day[l.day] = per_day.get(l.day, 0.0) + l.amount
            bad = [d for d, v in per_day.items() if abs(v) >= _LEDGER_EPS]
            if bad:
                raise ValueError(f"books: lines for {bad[0]} do not balance")
            for l in lines:
                _ledger_account_id(tid, l.account_key)  # creates a new expense account; raises if missing
            # An event when every key is new (a bill, a bill getting paid);
            # a correction when it changes or removes something already posted.
            is_event = _ledger_all_still_desired(posted + start_lines, desired)
            entry_kind = 'event' if is_event else 'correction'
            groups.setdefault((tid, entry_kind), []).append(
                (_ledger_memo(kind, values, change, is_event), (kind, oid), lines))
        except Exception as e:
            logging.exception("books: could not post %s %s (%s)", kind, oid, change)
            problems.append({'tenant_id': tid, 'source_type': kind, 'source_id': oid,
                             'error': f"{type(e).__name__}: {e}"[:2000], 'created_at': datetime.utcnow()})

    who = _ledger_who() if groups else None
    for (tid, entry_kind), items in groups.items():
        try:
            _post_line_groups(tid, entry_kind, items, who=who)
        except Exception as e:
            # Only a validation error can land here (nothing written yet).
            logging.exception("books: could not post a %s entry", entry_kind)
            for _, source, _ in items:
                problems.append({'tenant_id': tid, 'source_type': source[0], 'source_id': source[1],
                                 'error': f"{type(e).__name__}: {e}"[:2000],
                                 'created_at': datetime.utcnow()})
    if problems:
        session.execute(LedgerProblem.__table__.insert(), problems)
        problems.clear()


@_sa_event.listens_for(db.session, "after_commit")
@_sa_event.listens_for(db.session, "after_rollback")
def _drop_ledger_caches(session):
    if session.in_nested_transaction():
        # These events fire for savepoints too. A released savepoint keeps its
        # rows, so every cache is still right; a rolled-back one is handled
        # by _drop_ledger_caches_after_savepoint.
        return
    for key in _LEDGER_CACHE_KEYS:
        session.info.pop(key, None)


@_sa_event.listens_for(db.session, "after_soft_rollback")
def _drop_ledger_caches_after_savepoint(session, previous_transaction):
    """A rolled-back savepoint may have taken accounts, entries or posted
    lines this transaction created with it."""
    if previous_transaction.nested:
        session.info.pop('ledger_accounts', None)
        session.info.pop('ledger_entries', None)
        # Its party totals and balance changes went with it: back to what
        # they were when the savepoint began.
        saved = session.info.get('ledger_savepoints', {}).pop(id(previous_transaction), None) or {}
        for key in _LEDGER_SAVEPOINT_KEYS:
            if saved.get(key):
                session.info[key] = saved[key]
            else:
                session.info.pop(key, None)


@_sa_event.listens_for(db.session, "after_transaction_create")
def _ledger_savepoint_snapshot(session, transaction):
    if transaction.nested:
        session.info.setdefault('ledger_savepoints', {})[id(transaction)] = {
            key: type(session.info[key])(session.info[key])
            for key in _LEDGER_SAVEPOINT_KEYS if session.info.get(key)}


@_sa_event.listens_for(db.session, "after_flush")
def _capture_new_party_balances(session, flush_context):
    """Safety net, part 1 for parties created in this flush: their whole
    starting balance is a change (now that they have an id)."""
    for obj in session.new:
        party_type = _LEDGER_PARTY_TYPES.get(type(obj))
        if party_type is None:
            continue
        try:
            state = db.inspect(obj)
            value = state.dict.get('balance')
            tid = state.dict.get('tenant_id')
            pk = state.identity[0] if state.identity else state.dict.get('id')
            if value is None or _is_sql_expression(value) or tid is None or pk is None:
                continue
            if abs(float(value)) < 1e-9 or not _books_started(tid):
                continue
            deltas = session.info.setdefault('ledger_party_delta', {})
            key = (tid, party_type, pk)
            deltas[key] = round(deltas.get(key, 0.0) + float(value), 4)
        except Exception:
            logging.exception("books: could not read a new %s balance", type(obj).__name__)


def _ledger_problem(tenant_id, source_type, source_id, error):
    """Best effort: record a books failure without breaking the caller."""
    try:
        db.session.execute(LedgerProblem.__table__.insert(), [{
            'tenant_id': tenant_id, 'source_type': source_type[:30], 'source_id': source_id,
            'error': str(error)[:2000], 'created_at': datetime.utcnow()}])
    except Exception:
        logging.exception("books: could not record a problem")


def _ledger_note_manual(obj, party_type, delta_balance, memo):
    """Post a stored-balance change that has no record behind it (a hand-typed
    balance, an opening balance, restored credit) as a `correction` against
    Balance corrections, dated today. Its party total lands in
    ledger_party_posted, so the safety net sees the change as explained.
    Never raises: a failure is logged and kept as a LedgerProblem (and the
    safety net then posts the change as unexplained)."""
    tid = None
    try:
        tid = getattr(obj, 'tenant_id', None)
        if tid is None:
            tid = current_tenant_id()
        # Decide before any flush: a tenant without books must not pay for
        # (or be broken by) an extra flush here.
        if tid is None or not _books_started(tid):
            return
        if getattr(obj, 'id', None) is None:
            db.session.flush()  # a new party: needs its id
        _, today = _ledger_context(tid)
        lines = _books.balance_delta_to_lines(party_type, obj.id, delta_balance, today)
        if lines:
            _post_lines(tid, lines, 'correction', memo)
    except Exception as e:
        logging.exception("books: could not post a %s balance change", party_type)
        if tid is not None:
            _ledger_problem(tid, f'balance_{party_type}', getattr(obj, 'id', None),
                            f"{type(e).__name__}: {e}")


def _ledger_write_off_customer(customer):
    """Customer delete: move the customer's books balance (what they still
    owed, or their credit) to Balance corrections in one entry. Their bills,
    receipts and refunds stay posted (_post_ledger skips the cascade)."""
    tid = customer.tenant_id
    try:
        if tid is None or not _books_started(tid):
            return
        db.session.flush()  # anything still pending for this customer posts first
        key = (tid, 'customer', customer.id)
        with db.session.no_autoflush:
            total = db.session.execute(
                db.select(func.coalesce(func.sum(JournalLine.debit - JournalLine.credit), 0))
                .where(JournalLine.tenant_id == tid, JournalLine.party_type == 'customer',
                       JournalLine.party_id == customer.id)).scalar()
        balance = _books.party_balance_from_books('customer', float(total or 0))
        _, today = _ledger_context(tid)
        lines = _books.balance_delta_to_lines('customer', customer.id, -balance, today)
        if lines:
            _post_lines(tid, lines, 'correction', f"Customer deleted: {customer.name}")
        # The stored balance leaves with the row; nothing left to explain.
        db.session.info.setdefault('ledger_party_explained', set()).add(key)
    except Exception as e:
        logging.exception("books: could not write off deleted customer %s", customer.id)
        if tid is not None:
            _ledger_problem(tid, 'customer_delete', customer.id, f"{type(e).__name__}: {e}")


@_sa_event.listens_for(db.session, "before_commit")
def _ledger_safety_net(session):
    """Safety net, part 2: within the transaction now committing, any stored
    balance change the posted party lines do not account for is posted to
    Balance corrections as an `unexplained` entry, so the books always agree
    with the stored balances and an unmapped path shows on the Books check.
    Never raises into the commit (the flush below is the commit's own)."""
    if session.in_nested_transaction():
        return  # a savepoint release; the outer commit checks the whole transaction
    if (not session.info.get('ledger_party_delta') and not session.info.get('ledger_party_posted')
            and not (session.new or session.dirty or session.deleted)):
        return
    # before_commit runs before the commit's final flush: flush now so every
    # change and its lines are counted.
    session.flush()
    deltas = session.info.pop('ledger_party_delta', None) or {}
    posted = session.info.pop('ledger_party_posted', None) or {}
    explained = session.info.pop('ledger_party_explained', None) or set()
    try:
        by_tenant = {}
        for key in set(deltas) | set(posted):
            if key in explained:
                continue
            tid, party_type, party_id = key
            unexplained = round(deltas.get(key, 0.0)
                                - _books.party_balance_from_books(party_type, posted.get(key, 0.0)), 4)
            if abs(unexplained) >= 0.005:
                by_tenant.setdefault(tid, []).append((party_type, party_id, unexplained))
        if not by_tenant:
            return
        where = (request.endpoint if has_request_context() else None) or 'background'
        memo = f"Unexplained balance change ({where})"
        who = _ledger_who()
        for tid, found in by_tenant.items():
            try:
                _, today = _ledger_context(tid)
                items = [(memo, None, _books.balance_delta_to_lines(pt, pid, amount, today))
                         for pt, pid, amount in sorted(found)]
                _post_line_groups(tid, 'unexplained', items, who=who)
                logging.warning("books: tenant %s, unexplained balance change(s) %s at %s",
                                tid, found, where)
            except Exception as e:
                logging.exception("books: could not post unexplained balance changes for tenant %s", tid)
                for pt, pid, amount in found:
                    _ledger_problem(tid, f'balance_{pt}', pid,
                                    f"unexplained {amount:+.4f} not posted: {type(e).__name__}: {e}")
    except Exception:
        logging.exception("books: safety net failed")
    finally:
        # Posting above refills these; this transaction is done with them.
        session.info.pop('ledger_party_posted', None)
        session.info.pop('ledger_party_delta', None)


def _customer_whatsapp_sender(customer, event_type, context):
    customer_id, tenant_id = customer.id, customer.tenant_id

    def send():
        try:
            recipient = Customer.query.filter_by(id=customer_id, tenant_id=tenant_id).first()
            if recipient:
                send_whatsapp_message(recipient, event_type=event_type, context=context)
        except Exception:
            logging.exception("WhatsApp %s send failed for customer %s in tenant %s",
                              event_type, customer_id, tenant_id)

    return send


def _dispatch_customer_notifications(notifications):
    if not notifications:
        return

    def send_all():
        for send in notifications:
            send()

    whatsapp_inbox.run_background(app, send_all, pool=BULK_NOTIFY_GREENLET_POOL)


def _maybe_create_customer_payment_link(payment, customer, notify_later=None):
    """If the given (already-`db.session.add`ed, not-yet-committed, paid=False)
    Payment's tenant has TenantWhishSettings.enabled (which already implies
    Pro-plan, since Task 3 gates enabling it) and the Payment's currency is
    Whish-supported, create a pending CustomerPaymentLink for it. Silently
    no-ops (does NOT raise, does NOT block the caller's own commit) for every
    other case -- generating a payment link is a value-add on top of Payment
    creation, never a precondition for it. See
    docs/superpowers/specs/2026-08-27-tenant-whish-customer-payments-design.md,
    Payment flow step 1.

    Call this AFTER db.session.add(payment) and BEFORE the caller's own
    db.session.commit() -- payment.id is not required (SQLAlchemy resolves
    the relationship via the pending object itself at flush time), but
    payment.currency/amount must already be set. Deliberately reads
    tenant_id from `customer`, NOT `payment` -- most call sites never set
    Payment.tenant_id explicitly, relying on the _stamp_tenant_id before_flush
    listener, which has not run yet at this point; `customer` is always
    already a real, tenant-scoped object here (either an existing persisted
    row, or freshly built via new_for_tenant(), which sets tenant_id eagerly
    at construction) -- confirmed at every one of this task's 10 call sites,
    not assumed. When notify_later is provided, append a WhatsApp sender
    for the caller to dispatch after committing the link."""
    try:
        if not modules.is_enabled(db.session.get(Tenant, customer.tenant_id), 'whish_payments'):
            return None
        whish_settings = TenantWhishSettings.query.filter_by(tenant_id=customer.tenant_id, enabled=True).first()
        if not whish_settings:
            return None
        # Several call sites never set Payment.currency explicitly, relying on
        # the column's Python-side default='USD' -- which SQLAlchemy applies
        # during flush, not necessarily by the time this runs. Read the
        # eventual effective value directly rather than depend on ORM
        # flush-timing: 'USD' matches Payment.currency's own column default.
        effective_currency = payment.currency or 'USD'
        if effective_currency not in ('USD', 'LBP'):
            logging.info(f"Skipping Whish customer-payment-link for payment (tenant {customer.tenant_id}): "
                         f"currency {effective_currency} not Whish-supported.")
            return None
        link = CustomerPaymentLink(
            tenant_id=customer.tenant_id,
            customer_id=customer.id,
            payment=payment,  # relationship assignment -- resolves payment_id at flush even pre-commit
            amount=payment.amount,
            currency=effective_currency,
            view_token=secrets.token_urlsafe(32),
            callback_token=secrets.token_urlsafe(32),
            status='pending',
            expires_at=datetime.utcnow() + timedelta(days=7),
        )
        db.session.add(link)
        context = {'view_token': link.view_token, 'amount': float(link.amount), 'currency': effective_currency}
        if notify_later is None:
            try:
                send_whatsapp_message(customer, 'payment_link', context=context)
            except Exception:
                logging.exception("Payment link WhatsApp send failed for tenant %s", customer.tenant_id)
        else:
            notify_later.append(_customer_whatsapp_sender(customer, 'payment_link', context))
        return link
    except Exception as e:
        # Never let link generation break the underlying Payment creation --
        # matches this file's established pattern for send_whatsapp_message's
        # own try/except (a notification/delivery side effect must not abort
        # the primary financial transaction it's attached to).
        logging.error(f"Failed to create CustomerPaymentLink for payment (tenant {customer.tenant_id}): {e}")
        return None



class BalanceReasonRequired(Exception):
    """A balance was typed over by hand without saying why."""
    def __init__(self):
        super().__init__('A reason is required to change the balance by hand.')


def _adjust_balance(obj, party_type, raw_new, data):
    """Set obj.balance to a hand-typed value as a dated adjustment: the change
    needs a reason ('balance_reason'), which is kept in the party's balance
    log and in Finance > History. A value equal to the current balance is not
    a change and needs nothing. Raises BalanceReasonRequired / ValueError."""
    new = float(raw_new)
    if not math.isfinite(new):
        raise ValueError('Balance must be a number.')
    old = float(obj.balance or 0)
    if abs(new - old) < 0.005:
        return False
    reason = str((data or {}).get('balance_reason') or '').strip()[:250]
    if not reason:
        raise BalanceReasonRequired()
    _note_balance_reason(obj, f'Adjustment: {reason}')
    obj.balance = new
    _ledger_note_manual(obj, party_type, new - old, f'Adjustment: {reason}')
    try:
        who = get_jwt_identity()
    except Exception:
        who = None
    db.session.add(AuditLog(
        tenant_id=obj.tenant_id, entity='balance_adjustment', entity_id=None, action='update',
        party_type=party_type, party_id=obj.id, amount=round(new - old, 4),
        changes=json.dumps({'balance': [round(old, 4), round(new, 4)]}),
        note=reason, changed_by=str(who)[:100] if who else None))
    return True


@app.errorhandler(BalanceReasonRequired)
def _balance_reason_required(_e):
    db.session.rollback()
    return jsonify({'error': str(_e), 'message': str(_e), 'code': 'balance_reason_required'}), 400


# Schema is owned by Alembic (flask db upgrade). No import-time create_all or
# home-grown ALTERs. Tests build their own schema via tests/conftest.py.

def admin_required():
    """Caller must hold the 'admin' role. Checked by membership in the
    comma-separated role string (like _jwt_roles() callers elsewhere), not
    equality: a user with 'admin,finance' used to see admin-only pages in the
    frontend (which checks membership) yet get 403 from every request."""
    def wrapper(fn):
        @wraps(fn)
        def decorator(*args, **kwargs):
            verify_jwt_in_request()
            if 'admin' in _jwt_roles():
                return fn(*args, **kwargs)
            else:
                return jsonify(msg="Admins only!"), 403
        return decorator
    return wrapper


def _jwt_roles():
    """The caller's roles, lowercased. `role` is a comma-separated string
    (e.g. 'admin,finance'), unlike admin_required()'s strict equality check
    above -- split and check membership, not equality."""
    return [r.strip().lower() for r in (get_jwt().get('role') or '').split(',')]


def admin_or_finance_required():
    """Same admin/finance boundary already enforced (via a duplicated inline
    check) on the payment endpoints -- applied here to the subscription-
    mutating actions (renew/cancel/activate/delete) so that giving
    'employee' users read access to the Subscriptions page doesn't also
    silently hand them the ability to call these directly, bypassing a
    frontend that merely hides the buttons."""
    def wrapper(fn):
        @wraps(fn)
        def decorator(*args, **kwargs):
            verify_jwt_in_request()
            roles = _jwt_roles()
            if 'admin' in roles or 'finance' in roles:
                return fn(*args, **kwargs)
            else:
                return jsonify(msg="Admins or finance only!"), 403
        return decorator
    return wrapper


DOUBLE_SUBMIT_WINDOW = timedelta(seconds=10)


def _submit_guard_who():
    """Hash of (tenant, user) for the current request, or None without a JWT."""
    try:
        who = get_jwt_identity()
    except Exception:
        who = None
    if not who:
        return None
    try:
        tid = current_tenant_id()
    except Exception:
        tid = None
    return hashlib.sha256(json.dumps([tid, str(who)]).encode('utf-8')).hexdigest()


def _submit_guard_key(who):
    body = request.get_json(silent=True)
    if body is None:
        body = request.get_data(as_text=True) or ''
    canonical = json.dumps([who, request.method, request.path, body], sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


@app.after_request
def _clear_submit_guards_on_other_writes(response):
    """A duplicate is the same money request twice in a row. Any other
    successful write by the same user in between (a revert, a delete, an
    edit) means the repeat is deliberate, so their claims are dropped."""
    try:
        if (request.method in ('POST', 'PUT', 'PATCH', 'DELETE') and response.status_code < 400
                and not request.environ.get('servicebills.submit_guard')):
            who = _submit_guard_who()
            if who:
                SubmitGuard.query.filter_by(who=who).delete(synchronize_session=False)
                db.session.commit()
    except Exception:
        db.session.rollback()
    return response


def no_double_submit(fn):
    """Refuse the same money request (same user, route and body) a second
    time within DOUBLE_SUBMIT_WINDOW. The first copy claims a SubmitGuard row
    and commits it before running, so a copy arriving at the same moment on
    another worker hits the unique key and gets 409. A request that fails
    (any 4xx/5xx) gives its claim back, so correcting and resending works.
    Place it below @jwt_required and the role checks."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        request.environ['servicebills.submit_guard'] = True
        who = _submit_guard_who()
        if not who:
            return fn(*args, **kwargs)
        key = _submit_guard_key(who)
        now = datetime.utcnow()
        try:
            SubmitGuard.query.filter(SubmitGuard.created_at < now - DOUBLE_SUBMIT_WINDOW).delete(
                synchronize_session=False)
            # A different money request by the same user also ends the window.
            SubmitGuard.query.filter(SubmitGuard.who == who, SubmitGuard.key != key).delete(
                synchronize_session=False)
            db.session.add(SubmitGuard(key=key, who=who, created_at=now))
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return jsonify(
                error='This was already submitted a moment ago and has been recorded. '
                      'Check the list before sending it again.',
                duplicate=True), 409

        def release():
            try:
                db.session.rollback()
                SubmitGuard.query.filter_by(key=key).delete(synchronize_session=False)
                db.session.commit()
            except Exception:
                db.session.rollback()
                logging.exception("could not release a submit guard")

        try:
            rv = fn(*args, **kwargs)
        except Exception:
            release()
            raise
        if make_response(rv).status_code >= 400:
            release()
        return rv
    return wrapper


def subscription_desk_required():
    """Admin/finance plus the office 'cashier' role: the front-desk employee
    who serves walk-in customers. Gates what they handle at the counter:
    add/edit customers, renew/cancel/activate (single and bulk), add a
    charge, generate future payments.

    Still narrower than admin_or_finance_required(): deleting customers or
    payments stays there. The one hard line for a cashier is that they can
    *collect* money but never record it as received -- enforced in
    mark_payment_as_paid() (no 'pay'), add_payment() (no pre_payment) and
    update_customer() (no 'balance'), since each of those credits the
    customer's balance the same way confirming a payment does."""
    def wrapper(fn):
        @wraps(fn)
        def decorator(*args, **kwargs):
            verify_jwt_in_request()
            if any(r in ('admin', 'finance', 'cashier') for r in _jwt_roles()):
                return fn(*args, **kwargs)
            return jsonify(msg="Not authorized to manage subscriptions"), 403
        return decorator
    return wrapper


def _is_cashier_only():
    """True for a cashier who doesn't also hold admin/finance."""
    roles = _jwt_roles()
    return 'cashier' in roles and 'admin' not in roles and 'finance' not in roles


NETWORK_VIEW_ROLES = ('admin', 'finance', 'employee', 'collector', 'cashier')


def network_view_required():
    """Read access to the Network Tree page, widened past admin/finance to the
    two field-facing roles: an 'employee' taking the support call and a
    'collector' standing at the door both need to see which ONU a customer
    sits behind and whether it is down.

    Read-only by construction: this gates the tree, the on-demand OLT/CCR
    check and its job polling, and nothing else. The label matcher
    (GET/POST .../label-matches[/apply]) writes Customer.onu_mac_address and
    stays on admin_or_finance_required(), as does every device create/edit --
    otherwise widening the page would quietly widen who can rewrite the
    customer<->ONU mapping."""
    def wrapper(fn):
        @wraps(fn)
        def decorator(*args, **kwargs):
            verify_jwt_in_request()
            if any(r in NETWORK_VIEW_ROLES for r in _jwt_roles()):
                return fn(*args, **kwargs)
            return jsonify(msg="Not authorized to view the network"), 403
        return decorator
    return wrapper


UPLOAD_FOLDER = 'uploads/'
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'svg', 'webp'}
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def _parse_bool_form_field(raw, default=False):
    """multipart/form-data has no native boolean type -- values arrive as
    strings (or the field is simply absent). Accepts the common truthy
    spellings a frontend checkbox is likely to send; anything else (or a
    missing/None value) falls back to `default`."""
    if raw is None:
        return default
    return str(raw).strip().lower() in ('true', '1', 'on', 'yes')

if not os.path.exists(app.config['UPLOAD_FOLDER']):
    os.makedirs(app.config['UPLOAD_FOLDER'])



# --- NEW HELPER FUNCTION ---
_MONEY_EPS = 0.005


PAID_VIA_VALUES = ('cash', 'whish')


def _paid_via(data, current=None):
    """'paid_via' from a request body: None for cash (the default, stored as
    NULL like every row before this field existed) or 'whish'. Keeps
    `current` when the field is absent. Raises ValueError on anything else."""
    if 'paid_via' not in (data or {}):
        return current
    value = (data.get('paid_via') or 'cash').strip().lower()
    if value not in PAID_VIA_VALUES:
        raise ValueError("paid_via must be 'cash' or 'whish'.")
    return None if value == 'cash' else value


def _open_bills(customer, uncollected_only=False):
    """The customer's unpaid bills, oldest first (prepayment and refund rows
    are never bills). Scoped by the customer's own tenant so it works from a
    request or the context-less scheduler."""
    q = Payment.query.filter_by(tenant_id=customer.tenant_id, customer_id=customer.id, paid=False).filter(
        Payment.pre_payment.isnot(True), Payment.is_refund.isnot(True))
    if uncollected_only:
        q = q.filter(Payment.collected.isnot(True))
    return q.order_by(Payment.date.asc(), Payment.id.asc()).all()


def _split_bill(bill, portion, customer, notify_later=None):
    """Shrink `bill` to `portion` and add an unpaid row for the rest (same
    currency, locked FX rate, date and reason). Returns the new row. The
    balance is NOT touched: the original bill already debited the full
    amount, and the two rows together still sum to it."""
    remainder = Payment(
        tenant_id=bill.tenant_id or customer.tenant_id,
        customer_id=bill.customer_id,
        amount=round(float(bill.amount) - portion, 4),
        currency=bill.currency,
        fx_rate_to_reporting=bill.fx_rate_to_reporting,
        reason=bill.reason,
        paid=False,
        date=bill.date,
        pre_payment=bill.pre_payment,
    )
    bill.amount = portion
    db.session.add(remainder)
    _maybe_create_customer_payment_link(remainder, customer, notify_later=notify_later)
    return remainder


def apply_customer_balance_to_unpaid_payments(customer, notify_later=None, *, bills=None):
    """Settle the customer's unpaid bills out of credit they already have.

    Customer.balance is the NET position: every path that creates an unpaid
    bill debits it in the same transaction, and paying a bill credits it back.
    So money received but not yet matched to a bill is
    balance + sum(unpaid bills) -- NOT balance alone. (Treating balance alone
    as the credit was the bug this replaces: credit 25 + bill 25 left the bill
    unpaid at balance 0, and credit 50 + bill 25 paid it but took the balance
    to 0 instead of 25. See
    docs/superpowers/specs/2026-10-05-receive-payment-and-statement-design.md.)

    Settles oldest bills first, splitting the last one if the credit covers
    only part of it, and marks them settled_from_credit. Bills a collector is
    already holding cash for (collected, unconfirmed) are left to that
    collection. The balance itself never changes here. Caller commits."""
    if bills is None:
        bills = _open_bills(customer)
    if not bills:
        return
    credit = float(customer.balance or 0) + sum(float(b.amount) for b in bills)
    if credit <= _MONEY_EPS:
        return
    now = datetime.utcnow()
    for bill in bills:
        if credit <= _MONEY_EPS:
            break
        if bill.collected:
            continue
        amount = float(bill.amount)
        if credit + _MONEY_EPS < amount:
            _split_bill(bill, round(credit, 4), customer, notify_later=notify_later)
            amount = float(bill.amount)
        bill.paid = True
        bill.paid_at = now
        bill.settled_from_credit = True
        credit -= amount
        logging.info(f"Settled bill {bill.id} ({amount}) for customer {customer.id} from existing credit.")



def reopen_bills_no_longer_covered_by_credit(customer, withdrawn):
    """The mirror of apply_customer_balance_to_unpaid_payments: when credit is
    taken away (a prepayment reverted, deleted or refunded) after it already
    settled bills, those bills are no longer paid by anything. Without this
    they stayed marked "paid from credit" while the customer owed the money
    with no open bill to collect it against.

    Reopens the newest credit-settled bills until the customer's credit
    (balance + open bills) is no longer negative, then lets the normal
    settlement re-pay whatever part the remaining credit still covers. Like
    the settlement itself it never moves the balance. `withdrawn` is the credit
    just taken away: never more than that is reopened, so a shortfall the
    customer already had for some other reason (a refund on a cash bill, an
    old manual edit) does not start reopening bills. Caller commits."""
    shortfall = -(float(customer.balance or 0) + sum(float(b.amount) for b in _open_bills(customer)))
    shortfall = min(shortfall, float(withdrawn or 0))
    if shortfall <= _MONEY_EPS:
        return
    settled = Payment.query.filter_by(
        tenant_id=customer.tenant_id, customer_id=customer.id, paid=True, settled_from_credit=True
    ).filter(Payment.pre_payment.isnot(True), Payment.is_refund.isnot(True)
             ).order_by(Payment.date.desc(), Payment.id.desc()).all()
    for bill in settled:
        if shortfall <= _MONEY_EPS:
            break
        bill.paid = False
        bill.paid_at = None
        bill.settled_from_credit = False
        shortfall -= float(bill.amount)
        logging.info(f"Reopened bill {bill.id} for customer {customer.id}: its credit was withdrawn.")
    db.session.flush()
    apply_customer_balance_to_unpaid_payments(customer)


def _credit_withdrawn_by_removing(payment):
    """Credit that reverting or deleting `payment` takes away from its
    customer: a received prepayment's amount, nothing for any other row."""
    if payment.pre_payment and payment.paid and not payment.is_refund:
        return float(payment.amount)
    return 0.0


def _balance_delta_on_delete(payment):
    """What removing `payment` does to its customer's balance: exactly the
    opposite of everything the row did to it while it existed.

    - bill, unpaid: creating it debited the balance      -> credit it back
    - bill, settled from credit: only the debit happened
      (the settlement never touched the balance)         -> credit it back
    - bill, paid in cash or gratis: debit + credit = 0   -> nothing
    - prepayment, paid: it credited the balance          -> debit it
    - refund, paid: it debited the balance               -> credit it back
    - prepayment / refund, unpaid (i.e. reverted): the
      revert already undid its effect                    -> nothing"""
    amount = float(payment.amount)
    if payment.is_refund:
        return amount if payment.paid else 0.0
    if payment.pre_payment:
        return -amount if payment.paid else 0.0
    if not payment.paid or payment.settled_from_credit:
        return amount
    return 0.0


def has_pending_payment(customer_id, billing_date, tenant_id):
    """
    Check if a pending payment already exists for the customer for the given billing date.
    tenant_id is explicit so this works in both request and scheduler contexts.
    """
    existing_payment = Payment.query.filter_by(
        tenant_id=tenant_id,
        customer_id=customer_id,
        paid=False,
        date=billing_date
    ).first()
    return existing_payment is not None


def has_pending_reseller_charge(customer_id, billing_date, tenant_id):
    """
    Reseller-linked customers never get a Payment row (the charge goes to the
    reseller's balance instead), so has_pending_payment() can never see them and
    is a permanent no-op for this branch. Check the ResellerPayment ledger
    (scoped to this customer) instead, so a cycle can't be billed twice.
    """
    existing_charge = ResellerPayment.query.filter_by(
        tenant_id=tenant_id,
        customer_id=customer_id,
        type='credit_added',
        date=billing_date
    ).first()
    return existing_charge is not None


def _create_tenant_with_admin(business_name, username, password, email=None, plan="free", tenant=None):
    """Create a tenant (unique slug), seed its defaults and an admin user. Flushes, never commits.

    Pass an existing, still-unclaimed `tenant` to adopt it instead of creating a new
    one (on-prem setup: migration b9f49987a15b always inserts a placeholder
    'Default Business' tenant, even into an empty database)."""
    slug = re.sub(r'[^a-z0-9]+', '-', business_name.lower()).strip('-')[:80] or 'tenant'
    base = slug
    i = 1
    while Tenant.query.filter(Tenant.slug == slug, Tenant.id != (tenant.id if tenant else None)).first():
        i += 1
        slug = f"{base}-{i}"
    if tenant is None:
        tenant = Tenant(name=business_name, slug=slug, plan=plan)
        db.session.add(tenant)
    else:
        tenant.name, tenant.slug, tenant.plan = business_name, slug, plan
    db.session.flush()  # assign tenant.id before creating the user
    seed_default_expense_categories(tenant.id)

    new_user = User(username=username, role='admin', tenant_id=tenant.id, email=email)
    new_user.set_password(password)
    db.session.add(new_user)
    db.session.flush()
    return tenant, new_user


@app.route('/api/register', methods=['POST'])
def register():
    data = request.json
    username = data.get('username')
    password = data.get('password')
    email = (data.get('email') or '').strip().lower() or None
    business_name = data.get('business_name') or username
    mobile = (data.get('mobile') or '').strip() or None
    if not username or not password:
        return jsonify({"msg": "Username and password required"}), 400
    if User.query.filter_by(username=username).first():
        return jsonify({"msg": "Username already exists"}), 409
    if email and User.query.filter_by(email=email).first():
        return jsonify({"msg": "Email already in use"}), 409

    if mobile and len(mobile) > 30:
        return jsonify({"msg": "Mobile number is too long"}), 400

    # Each registration provisions a new tenant (business); the registrant is its admin.
    tenant, new_user = _create_tenant_with_admin(business_name, username, password, email=email)
    tenant.contact_phone = mobile
    db.session.commit()

    # Send an email-verification link (best-effort; failure doesn't block signup).
    if email:
        try:
            token = _make_signed_token("email-verify", email)
            link = f"{Config.APP_BASE_URL}/verify?token={token}"
            email_util.send(email, "Verify your servicesBills email",
                            f"Welcome to servicesBills! Verify your email:\n\n{link}\n")
        except Exception as e:
            logging.warning(f"Verification email failed for {email}: {e}")

    return jsonify({"msg": "User created successfully", "tenant": tenant.to_dict()}), 201


@app.route('/api/verify-email', methods=['POST'])
def verify_email():
    token = (request.json or {}).get('token')
    email = _read_signed_token("email-verify", token, max_age=60 * 60 * 24 * 3) if token else None
    if not email:
        return jsonify({"msg": "Invalid or expired verification link"}), 400
    user = User.query.filter_by(email=email).first()
    if not user:
        return jsonify({"msg": "Invalid or expired verification link"}), 400
    user.email_verified = True
    db.session.commit()
    return jsonify({"msg": "Email verified"}), 200


@app.route('/api/forgot-password', methods=['POST'])
def forgot_password():
    email = ((request.json or {}).get('email') or '').strip().lower()
    # Always 200 (no user enumeration). Only send if the email actually exists.
    if email:
        user = User.query.filter_by(email=email).first()
        if user:
            try:
                token = _make_signed_token("password-reset", user.id)
                link = f"{Config.APP_BASE_URL}/reset-password?token={token}"
                email_util.send(email, "Reset your servicesBills password",
                                f"Reset your password (valid 1 hour):\n\n{link}\n")
            except Exception as e:
                logging.warning(f"Reset email failed for {email}: {e}")
    return jsonify({"msg": "If that email exists, a reset link has been sent."}), 200


@app.route('/api/reset-password', methods=['POST'])
def reset_password():
    data = request.json or {}
    token = data.get('token')
    new_password = data.get('new_password')
    if not new_password:
        return jsonify({"msg": "New password required"}), 400
    user_id = _read_signed_token("password-reset", token, max_age=60 * 60) if token else None
    if not user_id:
        return jsonify({"msg": "Invalid or expired reset link"}), 400
    user = db.session.get(User, user_id)
    if not user:
        return jsonify({"msg": "Invalid or expired reset link"}), 400
    user.set_password(new_password)
    db.session.commit()
    return jsonify({"msg": "Password updated"}), 200


# --- Billing (Stripe) ---------------------------------------------------------
import billing
import plans


@app.route('/api/billing/checkout', methods=['POST'])
@jwt_required()
@admin_required()
def billing_checkout():
    plan_name = (request.json or {}).get('plan', 'pro')
    price_id = plans.PLANS.get(plan_name, {}).get('stripe_price')
    if not price_id:
        return jsonify({"msg": f"Plan '{plan_name}' is not purchasable"}), 400
    tenant = current_tenant()
    try:
        url = billing.create_checkout_session(tenant, price_id)
    except Exception as e:
        logging.error(f"Stripe checkout failed: {e}")
        return jsonify({"msg": "Could not start checkout"}), 502
    return jsonify({"url": url}), 200


@app.route('/api/billing/portal', methods=['POST'])
@jwt_required()
@admin_required()
def billing_portal():
    tenant = current_tenant()
    if not tenant or not tenant.stripe_customer_id:
        return jsonify({"msg": "No billing account yet"}), 400
    try:
        url = billing.create_portal_session(tenant)
    except Exception as e:
        logging.error(f"Stripe portal failed: {e}")
        return jsonify({"msg": "Could not open billing portal"}), 502
    return jsonify({"url": url}), 200


import whish_billing


@app.route('/api/billing/whish/checkout', methods=['POST'])
@jwt_required()
@admin_required()
def billing_whish_checkout():
    data = request.json or {}
    cycle = data.get('cycle')
    if cycle not in ('monthly', 'yearly'):
        return jsonify({"msg": "cycle must be 'monthly' or 'yearly'"}), 400

    amount = plans.whish_price('pro', cycle)
    if amount is None:
        return jsonify({"msg": "Pro plan is not purchasable via Whish"}), 400

    tenant = current_tenant()
    settings = BusinessSettings.query.filter_by(tenant_id=tenant.id).first()

    external_id = uuid.uuid4().hex
    callback_token = uuid.uuid4().hex
    attempt = new_for_tenant(
        BillingPaymentAttempt,
        billing_cycle=cycle, amount=amount, currency='USD',
        whish_external_id=external_id, callback_token=callback_token, status='pending',
    )
    db.session.add(attempt)
    db.session.commit()

    try:
        redirect_url = whish_billing.create_payment(
            external_id=external_id, amount=amount, currency='USD', callback_token=callback_token,
            requestee=(settings.business_name if settings else tenant.name),
            target=(settings.mobile if settings else ''),
            email=(settings.email if settings else ''),
            invoice='ServiceBills Pro subscription',
        )
    except whish_billing.WhishAPIError as e:
        logging.error(f"Whish checkout failed for tenant {tenant.id}: {e}")
        attempt.status = 'failed'
        db.session.commit()
        return jsonify({"msg": "Could not start Whish checkout"}), 502

    return jsonify({"redirect": redirect_url}), 200


_WHISH_ATTEMPT_MAX_AGE = timedelta(hours=24)


def _apply_whish_payment_success(attempt):
    """Advance the paying tenant's plan/expiry. Extends from the current
    plan_expires_at if it's still in the future (an early renewal), else
    from now() -- matches the design spec's renewal semantics."""
    tenant = db.session.get(Tenant, attempt.tenant_id)
    now = datetime.utcnow()
    base = tenant.plan_expires_at if (tenant.plan_expires_at and tenant.plan_expires_at > now) else now
    delta = relativedelta(years=1) if attempt.billing_cycle == 'yearly' else relativedelta(months=1)
    tenant.plan = 'pro'
    tenant.plan_expires_at = base + delta
    tenant.plan_expiry_reminder_sent_at = None
    # Matches the Stripe checkout-completion path in billing.py: a successful
    # payment must reactivate a suspended tenant, since _SUSPEND_EXEMPT_PREFIXES
    # deliberately leaves billing/auth reachable while suspended specifically so
    # a delinquent tenant can log in and pay its way back to active.
    tenant.status = 'active'
    attempt.status = 'succeeded'
    attempt.completed_at = now
    db.session.commit()


@app.route('/api/billing/whish/success', methods=['GET'])
def billing_whish_success():
    # Public: Whish redirects the customer's browser here after payment (see
    # the design spec for why this is a token-match model, not a signed
    # webhook). Never raises on a bad/missing/replayed order+token -- always
    # redirects somewhere sane.
    external_id = request.args.get('order')
    token = request.args.get('token')
    attempt = BillingPaymentAttempt.query.filter_by(whish_external_id=external_id).first()

    if (not attempt or attempt.status != 'pending' or not token
            or not secrets.compare_digest(attempt.callback_token.encode(), token.encode())
            or attempt.created_at < datetime.utcnow() - _WHISH_ATTEMPT_MAX_AGE):
        logging.warning(f"Whish success callback rejected: order={external_id}")
        return redirect(f"{Config.APP_BASE_URL}/billing?status=error")

    _apply_whish_payment_success(attempt)
    return redirect(f"{Config.APP_BASE_URL}/billing?status=success")


@app.route('/api/billing/whish/failure', methods=['GET'])
def billing_whish_failure():
    external_id = request.args.get('order')
    token = request.args.get('token')
    attempt = BillingPaymentAttempt.query.filter_by(whish_external_id=external_id).first()
    if attempt and attempt.status == 'pending' and token and secrets.compare_digest(attempt.callback_token.encode(), token.encode()):
        attempt.status = 'failed'
        db.session.commit()
    return redirect(f"{Config.APP_BASE_URL}/billing?status=failed")


@app.route('/api/tenant/me', methods=['GET'])
@jwt_required()
def tenant_me():
    t = current_tenant()
    if not t:
        return jsonify({"msg": "No tenant"}), 404
    return jsonify(t.to_dict()), 200


@app.route('/api/plans', methods=['GET'])
@jwt_required()
def list_plans():
    # Expose plan names + limits (never the Stripe price/secret) for pricing cards.
    return jsonify({
        name: {"max_customers": p["max_customers"], "whatsapp_api": p["whatsapp_api"]}
        for name, p in plans.PLANS.items()
    }), 200


@app.route('/api/billing/config', methods=['GET'])
@jwt_required()
def billing_config():
    # Tells the UI which upgrade paths to show. Contact-to-upgrade is always on;
    # Stripe checkout appears only once keys + a Pro price are configured (kept
    # dormant, not removed -- see the Whish design spec for why); Whish appears
    # only once real channel/secret credentials have been issued.
    stripe_enabled = bool(Config.STRIPE_SECRET_KEY and plans.PLANS.get('pro', {}).get('stripe_price'))
    whish_enabled = bool(Config.WHISH_CHANNEL and Config.WHISH_SECRET)
    return jsonify({"stripe_enabled": stripe_enabled, "whish_enabled": whish_enabled, "contact_enabled": True}), 200


@app.route('/api/billing/contact', methods=['POST'])
@jwt_required()
@admin_required()
def billing_contact():
    # Manual/offline upgrade path: record a request for the operator to action.
    data = request.json or {}
    req = new_for_tenant(
        UpgradeRequest,
        requested_plan=data.get('plan', 'pro'),
        contact_name=data.get('name'),
        contact_email=data.get('email'),
        contact_phone=data.get('phone'),
        message=data.get('message'),
        status='pending',
    )
    db.session.add(req)
    db.session.commit()
    # Best-effort operator notification (no-op in console mode / if unset).
    try:
        email_util.send(Config.MAIL_FROM, "servicesBills: new upgrade request",
                        f"Tenant {current_tenant_id()} requested {req.requested_plan}. "
                        f"Contact: {req.contact_name} / {req.contact_email} / {req.contact_phone}\n\n{req.message or ''}")
    except Exception as e:
        logging.warning(f"Upgrade-request notification failed: {e}")
    return jsonify({"msg": "Thanks — we'll contact you shortly to complete the upgrade."}), 201


@app.route('/api/stripe/webhook', methods=['POST'])
def stripe_webhook():
    # Public: Stripe calls this. Verify signature, then sync tenant state.
    # (One of two legitimate public endpoints — see exit-gate allowlist.)
    import stripe as _stripe
    payload = request.get_data()
    sig = request.headers.get('Stripe-Signature')
    try:
        event = _stripe.Webhook.construct_event(payload, sig, Config.STRIPE_WEBHOOK_SECRET)
    except Exception as e:
        logging.warning(f"Stripe webhook signature verification failed: {e}")
        return jsonify({"msg": "invalid signature"}), 400
    billing.handle_event(event)
    return jsonify({"status": "ok"}), 200


# --- Platform super-admin (cross-tenant; never uses tenant_query) -------------
@app.route('/api/admin/tenants', methods=['GET'])
@superadmin_required
def admin_list_tenants():
    settings_by_tenant = {s.tenant_id: s for s in BusinessSettings.query.all()}
    admins_by_tenant = {}
    for u in User.query.filter(User.tenant_id.isnot(None), User.role == 'admin').order_by(User.id).all():
        admins_by_tenant.setdefault(u.tenant_id, []).append(u)
    result = []
    for t in Tenant.query.order_by(Tenant.created_at.desc()).all():
        d = t.to_dict()
        d["customers"] = Customer.query.filter_by(tenant_id=t.id).count()
        d["users"] = User.query.filter_by(tenant_id=t.id).count()
        d["module_overrides"] = t.module_overrides or {}
        # Ways to reach the tenant: the mobile given at signup, the one in
        # their business settings (may differ or be the only one for older
        # tenants), and the admin login(s) with their email.
        bs = settings_by_tenant.get(t.id)
        d["contact_phone"] = t.contact_phone
        d["settings_mobile"] = bs.mobile if bs else None
        d["settings_email"] = bs.email if bs else None
        d["admins"] = [{"username": u.username, "email": u.email} for u in admins_by_tenant.get(t.id, [])]
        d["created_at"] = _iso_utc(t.created_at)
        result.append(d)
    return jsonify(result), 200


@app.route('/api/admin/tenants/<int:tid>/modules', methods=['POST'])
@superadmin_required
def admin_set_modules(tid):
    t = db.session.get(Tenant, tid)
    if not t:
        return jsonify({"msg": "Tenant not found"}), 404
    incoming = (request.get_json(silent=True) or {}).get("overrides")
    if not isinstance(incoming, dict):
        return jsonify({"msg": "overrides must be an object"}), 400
    current = dict(t.module_overrides or {})
    for key, val in incoming.items():
        if key in modules.ALWAYS_ON:
            return jsonify({"msg": f"{key} is always on"}), 400
        if key not in modules.PAID:
            return jsonify({"msg": f"Unknown module: {key}"}), 400
        if val is None:
            current.pop(key, None)
        elif isinstance(val, bool):
            current[key] = val
        else:
            return jsonify({"msg": f"{key}: expected true, false or null"}), 400
    t.module_overrides = current or None
    db.session.commit()
    return jsonify({"tenant": {**t.to_dict(), "module_overrides": t.module_overrides or {}}}), 200


@app.route('/api/admin/tenants/<int:tid>/suspend', methods=['POST'])
@superadmin_required
def admin_suspend_tenant(tid):
    t = db.session.get(Tenant, tid)
    if not t:
        return jsonify({"msg": "Tenant not found"}), 404
    t.status = "suspended"
    db.session.commit()
    return jsonify(t.to_dict()), 200


@app.route('/api/admin/tenants/<int:tid>/reactivate', methods=['POST'])
@superadmin_required
def admin_reactivate_tenant(tid):
    t = db.session.get(Tenant, tid)
    if not t:
        return jsonify({"msg": "Tenant not found"}), 404
    t.status = "active"
    db.session.commit()
    return jsonify(t.to_dict()), 200


# A superadmin "indefinite" grant is represented as a far-future
# plan_expires_at rather than NULL, since NULL means "not on a paid plan"
# to check_pro_plan_expirations_for_tenant (and to the to_dict()/UI
# contract) -- see that function's guard clause.
_PLAN_GRANT_INDEFINITE_YEARS = 100


@app.route('/api/admin/tenants/<int:tid>/set-plan', methods=['POST'])
@superadmin_required
def admin_set_plan(tid):
    # Manual upgrade/downgrade (offline payment path, before/without
    # Stripe/Whish), and manual Pro-period grants/extensions -- e.g. comping
    # the platform owner's own tenant, or a promotional Pro period for any
    # other tenant -- via the optional duration/plan_expires_at fields.
    # A grant is stored in the same field a paid Whish period uses, so it is
    # subject to check_pro_plan_expirations_for_tenant's reminder/grace/revert
    # logic exactly like any other Pro period -- no separate code path.
    data = request.json or {}
    plan = data.get('plan')
    if plan not in plans.PLANS:
        return jsonify({"msg": f"Unknown plan '{plan}'"}), 400
    t = db.session.get(Tenant, tid)
    if not t:
        return jsonify({"msg": "Tenant not found"}), 404

    # Optional: money received outside Whish for this grant (bank transfer,
    # cash...), recorded so it shows on the Billing tab. Validated before any
    # change so a bad amount doesn't leave the plan half-applied.
    payment = data.get('payment') or None
    if payment is not None:
        if plan != 'pro' or not isinstance(payment, dict):
            return jsonify({"msg": "payment can only be recorded with a Pro grant"}), 400
        try:
            pay_amount = float(payment.get('amount'))
        except (TypeError, ValueError):
            return jsonify({"msg": "payment.amount must be a number"}), 400
        if not pay_amount > 0:
            return jsonify({"msg": "payment.amount must be greater than 0"}), 400
        pay_method = payment.get('method') or 'transfer'
        if pay_method not in PLATFORM_PAYMENT_METHODS:
            return jsonify({"msg": f"Unknown payment method '{pay_method}'"}), 400
        pay_note = (str(payment.get('note') or '').strip() or None)
        if pay_note and len(pay_note) > 200:
            return jsonify({"msg": "payment.note is too long (200 max)"}), 400

    t.plan = plan

    if plan == 'pro':
        now = datetime.utcnow()
        raw_expiry = data.get('plan_expires_at')
        duration = data.get('duration')
        if raw_expiry:
            try:
                expires_at = datetime.fromisoformat(str(raw_expiry).replace('Z', '+00:00')).replace(tzinfo=None)
            except ValueError:
                return jsonify({"msg": "plan_expires_at must be an ISO date/datetime string"}), 400
            if expires_at <= now:
                return jsonify({"msg": "plan_expires_at must be in the future"}), 400
            t.plan_expires_at = expires_at
            t.plan_expiry_reminder_sent_at = None
        elif duration in ('1_month', '1_year', 'indefinite'):
            if duration == 'indefinite':
                expires_at = now + relativedelta(years=_PLAN_GRANT_INDEFINITE_YEARS)
            else:
                # Stack onto a still-active expiry (an early extension) the
                # same way a paid Whish renewal does -- see
                # _apply_whish_payment_success.
                base = t.plan_expires_at if (t.plan_expires_at and t.plan_expires_at > now) else now
                expires_at = base + (relativedelta(years=1) if duration == '1_year' else relativedelta(months=1))
            t.plan_expires_at = expires_at
            t.plan_expiry_reminder_sent_at = None
        elif duration:
            return jsonify({"msg": f"Unknown duration '{duration}'"}), 400
        # else: plan set to 'pro' with neither field given -- preserves the
        # pre-existing set-plan behavior (e.g. the contact-upgrade approval
        # flow), leaving plan_expires_at untouched.
    else:
        # Downgrading (or setting to any non-pro plan) clears the paid-through
        # timestamp, preserving the "NULL iff not on a paid plan" invariant.
        t.plan_expires_at = None
        t.plan_expiry_reminder_sent_at = None

    if payment is not None:
        db.session.add(PlatformPayment(
            tenant_id=t.id, amount=pay_amount, currency='USD', method=pay_method,
            period=(data.get('duration') or ('custom' if data.get('plan_expires_at') else None)),
            note=pay_note,
            recorded_by_id=getattr(User.query.filter_by(username=get_jwt_identity()).first(), 'id', None),
        ))

    # Resolve any pending upgrade requests for this tenant.
    for r in UpgradeRequest.query.filter_by(tenant_id=tid, status='pending').all():
        r.status = 'handled'
    db.session.commit()
    return jsonify(t.to_dict()), 200


@app.route('/api/admin/billing/payments', methods=['GET'])
@superadmin_required
def admin_billing_payments():
    """Every Pro-plan payment across tenants: Whish checkout attempts (any
    status) plus payments recorded manually on a Pro grant, newest first."""
    names = {t.id: t.name for t in Tenant.query.all()}
    rows = []
    for a in BillingPaymentAttempt.query.all():
        rows.append({
            "id": f"whish-{a.id}", "source": "whish", "tenant_id": a.tenant_id,
            "tenant_name": names.get(a.tenant_id), "amount": float(a.amount),
            "currency": a.currency, "method": "whish", "period": a.billing_cycle,
            "status": a.status, "note": None,
            "created_at": _iso_utc(a.created_at), "completed_at": _iso_utc(a.completed_at),
            "_sort": a.created_at,
        })
    recorders = {u.id: u.username for u in User.query.filter(User.tenant_id.is_(None)).all()}
    for p in PlatformPayment.query.all():
        rows.append({
            "id": f"manual-{p.id}", "source": "manual", "tenant_id": p.tenant_id,
            "tenant_name": names.get(p.tenant_id), "amount": float(p.amount),
            "currency": p.currency, "method": p.method, "period": p.period,
            "status": "succeeded", "note": p.note,
            "recorded_by": recorders.get(p.recorded_by_id),
            "created_at": _iso_utc(p.created_at), "completed_at": _iso_utc(p.created_at),
            "_sort": p.created_at,
        })
    rows.sort(key=lambda r: r["_sort"] or datetime.min, reverse=True)
    for r in rows:
        del r["_sort"]
    return jsonify(rows), 200


@app.route('/api/admin/upgrade-requests', methods=['GET'])
@superadmin_required
def admin_upgrade_requests():
    rows = UpgradeRequest.query.filter_by(status='pending').order_by(UpgradeRequest.created_at.desc()).all()
    out = []
    for r in rows:
        d = r.to_dict()
        t = db.session.get(Tenant, r.tenant_id)
        d["tenant_name"] = t.name if t else None
        out.append(d)
    return jsonify(out), 200


@app.cli.command("create-superadmin")
def create_superadmin():
    """Create a platform super-admin from SA_USERNAME/SA_PASSWORD/SA_EMAIL env vars."""
    u = os.environ.get("SA_USERNAME")
    p = os.environ.get("SA_PASSWORD")
    if not u or not p:
        print("Set SA_USERNAME and SA_PASSWORD"); return
    if User.query.filter_by(username=u).first():
        print(f"User {u} already exists"); return
    su = User(username=u, role="superadmin", tenant_id=None,
              email=os.environ.get("SA_EMAIL"), email_verified=True)
    su.set_password(p)
    db.session.add(su)
    db.session.commit()
    print(f"Super-admin '{u}' created.")


# --- Tenant lifecycle ---------------------------------------------------------
# A suspended tenant is blocked from data routes, but NOT from billing/auth — so
# it can still log in and pay to reactivate. (Deliberate: blocking at login would
# lock a delinquent tenant out of the very page that fixes billing.)
_SUSPEND_EXEMPT_PREFIXES = (
    "/api/billing", "/api/login", "/api/logout", "/api/stripe/webhook",
    "/api/verify-email", "/api/forgot-password", "/api/reset-password",
    "/api/tenant/", "/api/plans", "/api/admin/",
    # Its own secret-header auth, not a tenant JWT -- there is no tenant to
    # suspend-check against a cron trigger.
    "/api/internal/",
)


@app.before_request
def _block_suspended_tenants():
    path = request.path
    if not path.startswith("/api/") or any(path.startswith(p) for p in _SUSPEND_EXEMPT_PREFIXES):
        return
    try:
        verify_jwt_in_request(optional=True)
        claims = get_jwt()
    except Exception:
        return  # invalid/missing token — let the route's own auth respond
    tid = (claims or {}).get("tenant_id")
    if tid is not None:
        t = db.session.get(Tenant, tid)
        if t is not None and t.status != "active":
            return jsonify({"msg": "Subscription inactive. Update billing to continue."}), 402


# Columns withheld from /api/tenant/export per model. callback_token is the
# bearer secret that gates billing_whish_success (see that route) -- a tenant
# reading it back via their own export could self-grant Pro without paying.
# whish_external_id is redacted alongside it since it's the paired lookup key
# and a tenant has no legitimate need for either back via a data export.
_EXPORT_COLUMN_DENYLIST = {
    BillingPaymentAttempt: {"callback_token", "whish_external_id"},
    # token_hash is a bearer-secret hash, not tenant-visible data -- same
    # class of secret as callback_token above, just for a different feature.
    NetworkAgent: {"token_hash"},
    # Bearer-secret hashes for the MCP connector -- same class of secret as
    # NetworkAgent.token_hash above.
    McpGrant: {"code_hash", "code_challenge", "access_token_hash",
               "refresh_token_hash"},
    McpRotatedRefresh: {"token_hash"},
}


def _row_to_dict(row):
    denylist = _EXPORT_COLUMN_DENYLIST.get(type(row), ())
    out = {}
    for c in row.__table__.columns:
        if c.name in denylist:
            continue
        v = getattr(row, c.name)
        out[c.name] = v.isoformat() if isinstance(v, datetime) else v
    return out


@app.route('/api/tenant/export', methods=['GET'])
@jwt_required()
@admin_required()
def tenant_export():
    tid = current_tenant_id()
    export = {"tenant_id": tid}
    for model in TENANT_OWNED_MODELS:
        export[model.__tablename__] = [
            _row_to_dict(r) for r in model.query.filter_by(tenant_id=tid).all()
        ]
    return jsonify(export), 200


# Child-first order so intra-tenant FKs (payment->customer, etc.) don't block deletes on Postgres.
_TENANT_DELETE_ORDER = [
    # MCP connector rows hold FKs to user (and rotated-refresh/tool-call rows
    # to mcp_grant), so they go first: rotated refresh hashes, tool calls,
    # then grants.
    McpRotatedRefresh, McpToolCall, McpGrant,
    # FKs to upstream_provider and subscription_plan.
    UpstreamPlanLink, UpstreamSubscriber, UpstreamRead,
    # First: it holds FKs to customer, network_device, user and
    # network_agent_job, so every one of those must still exist when it goes.
    # SQLite does not enforce FKs, so getting this wrong is invisible locally
    # and only fails against production Postgres.
    NetworkWriteAudit,
    UpgradeRequest, BillingPaymentAttempt, PlatformPayment, PaymentReminder, GeneratedReceipt, ReceiptCounter, AddonPurchase, TicketLog, SupportTicket,
    CustomerFeedback, ServiceStatus, CustomerPaymentLink, CustomerWhishPaymentAttempt,
    # Books: lines before entries before accounts (FKs), all before Payment.
    JournalLine, JournalEntry, LedgerStartLine, LedgerProblem, LedgerAccount, LedgerState,
    Payment, ResellerPayment, SupplierPayment, BalanceLog, AuditLog,
    # WhatsAppMessage holds an FK to whatsapp_conversation, and
    # WhatsAppConversation holds an FK to customer, so both must be deleted
    # before Customer -- message before conversation -- or a tenant delete
    # raises ForeignKeyViolation on Postgres (SQLite doesn't enforce FKs, so
    # the gap would be invisible there).
    Expense, WhatsAppMessage, WhatsAppConversation, Customer, ServiceOutage, PushSubscription, BusinessSettings,
    WhatsAppConnectionEvent, WhatsAppSettings, WhatsAppTemplate, TenantWhishSettings, ExpenseCategory, Sector,
    SubscriptionPlan, Reseller, Supplier,
    # NetworkDevice arrived on the network-topology branch, so origin/main's
    # copy of this list never knew about it and won the merge. Without it a
    # tenant delete raises ForeignKeyViolation on Postgres (SQLite doesn't
    # enforce FKs, so the gap is invisible there). Position is now
    # constrained: Customer.network_device_id is an inbound FK to
    # network_device, so NetworkDevice must stay AFTER Customer in this
    # list, or a tenant delete raises ForeignKeyViolation against real
    # Postgres while staying silently green on SQLite.
    # Jobs reference network_device, so they must go before it. NetworkNode
    # (the geo fibre map) also holds an FK to network_device.id (olt_device_id),
    # so it too must precede NetworkDevice here or a tenant delete raises
    # ForeignKeyViolation on Postgres while passing silently on SQLite.
    NetworkAgentJob, NetworkAgent, NetworkNode,
    NetworkDevice,
    # Phase 3 fix: MonthlyProfitEstimate was missing here entirely. SQLite
    # doesn't enforce FK constraints, so a tenant delete silently orphaned
    # these rows there; Postgres correctly rejects the DELETE FROM tenant
    # with a ForeignKeyViolation instead, which is how this was actually
    # found -- test_superadmin_delete_removes_only_that_tenant only fails
    # against real Postgres, not SQLite. No child table references
    # MonthlyProfitEstimate, so its position in this list doesn't matter
    # beyond being before the tenant delete itself.
    MonthlyProfitEstimate,
]


@app.route('/api/admin/tenants/<int:tid>', methods=['DELETE'])
@superadmin_required
def admin_delete_tenant(tid):
    t = db.session.get(Tenant, tid)
    if not t:
        return jsonify({"msg": "Tenant not found"}), 404
    for model in _TENANT_DELETE_ORDER:
        model.query.filter_by(tenant_id=tid).delete()
    User.query.filter_by(tenant_id=tid).delete()
    db.session.delete(t)
    db.session.commit()
    return jsonify({"msg": "Tenant deleted"}), 200

@app.route('/api/users', methods=['GET'])
@jwt_required()
@admin_required()
def get_users():
    users = User.query.filter_by(tenant_id=current_tenant_id()).all()
    result = []
    for u in users:
        result.append({
            'id': u.id,
            'username': u.username,
            'role': u.role
        })
    return jsonify(result), 200

@app.route('/api/users', methods=['POST'])
@jwt_required()
@admin_required()
def create_user():
    data = request.json
    username = data.get('username')
    password = data.get('password')
    role = data.get('role', 'employee')
    
    if not username or not password:
        return jsonify({"msg": "Username and password required"}), 400
    if User.query.filter_by(username=username).first():
        return jsonify({"msg": "Username already exists"}), 409

    # New users are created inside the current admin's tenant only.
    new_user = User(username=username, role=role, tenant_id=get_jwt().get('tenant_id'))
    new_user.set_password(password)

    db.session.add(new_user)
    db.session.commit()
    return jsonify({"msg": "User created successfully"}), 201

@app.route('/api/users/<int:user_id>', methods=['PUT'])
@jwt_required()
@admin_required()
def update_user(user_id):
    user = User.query.filter_by(id=user_id, tenant_id=current_tenant_id()).first_or_404()
    data = request.json
    
    if 'role' in data:
        user.role = data['role']
    if 'password' in data and data['password'].strip() != '':
        user.set_password(data['password'])
        
    db.session.commit()
    return jsonify({"msg": "User updated successfully"}), 200

@app.route('/api/users/<int:user_id>', methods=['DELETE'])
@jwt_required()
@admin_required()
def delete_user(user_id):
    user = User.query.filter_by(id=user_id, tenant_id=current_tenant_id()).first_or_404()

    if user.role == 'admin':
        admin_count = User.query.filter_by(role='admin', tenant_id=current_tenant_id()).count()
        if admin_count <= 1:
            return jsonify({"msg": "Cannot delete the last admin"}), 400
            
    # Prevent user deleting themselves just in case? Optional, but good practice.
    current_username = get_jwt_identity()
    if user.username == current_username:
        return jsonify({"msg": "Cannot delete your own account"}), 400

    # Keep inbox messages this admin sent; just drop the author link (the FK
    # is ondelete='SET NULL' too -- this also covers SQLite in tests).
    WhatsAppMessage.query.filter_by(sent_by_user_id=user.id).update(
        {'sent_by_user_id': None}, synchronize_session=False)
    # AI-connector rows hold NOT NULL FKs to this user with no ondelete, so on
    # Postgres they would block the delete (offboarding 500s and the user keeps
    # web access). Remove them FK-safe: rotated refresh hashes, then tool-call
    # audit rows, then the grants themselves.
    grant_ids = [g.id for g in McpGrant.query.filter_by(user_id=user.id).with_entities(McpGrant.id)]
    if grant_ids:
        McpRotatedRefresh.query.filter(McpRotatedRefresh.grant_id.in_(grant_ids)).delete(
            synchronize_session=False)
    McpToolCall.query.filter(db.or_(McpToolCall.user_id == user.id,
                                    McpToolCall.grant_id.in_(grant_ids or [-1]))).delete(
        synchronize_session=False)
    McpGrant.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    db.session.delete(user)
    db.session.commit()
    return jsonify({"msg": "User deleted successfully"}), 200


@app.route('/api/login', methods=['POST'])
def login():
    data = request.json
    username = data.get('username')
    password = data.get('password')
    user = User.query.filter_by(username=username).first()
    if user and user.check_password(password):
        access_token = create_access_token(
            identity=username,
            additional_claims={'role': user.role, 'tenant_id': user.tenant_id}
        )
        return jsonify(access_token=access_token, user={'username': user.username, 'role': user.role})
    return jsonify({"msg": "Bad username or password"}), 401


@app.route('/uploads/<path:filename>')
@jwt_required()
def uploaded_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)        
        
def generate_missing_payments(tenant_id):
    """Generate missing billing entries for one tenant. Runs outside a request
    (scheduler), so every query/create is scoped by the explicit tenant_id."""
    try:
        pending_notifications = []
        # Clean up ONLY exactly $0.0 unpaid payments (do NOT touch negative credit notes or adjustments)
        zero_payments = Payment.query.filter_by(tenant_id=tenant_id).filter(Payment.paid == False, Payment.amount == 0.0).all()
        if zero_payments:
            for zp in zero_payments:
                db.session.delete(zp)
            db.session.commit()

        # Get all active customers
        customers = Customer.query.filter_by(tenant_id=tenant_id, is_subscription_active=True).all()

        plans = {p.id: p for p in SubscriptionPlan.query.filter_by(tenant_id=tenant_id)}
        resellers = {r.id: r for r in Reseller.query.filter_by(tenant_id=tenant_id)}
        # Refund dates are not billing anchors, even when pre_payment is false.
        last_bill_dates = dict(db.session.query(Payment.customer_id, func.max(Payment.date))
                               .filter_by(tenant_id=tenant_id, pre_payment=False)
                               .filter(Payment.is_refund.isnot(True))
                               .group_by(Payment.customer_id).all())

        # Every unpaid row blocks a duplicate date, but only actual bills
        # participate in credit settlement (same rules as _open_bills).
        pending_dates = set()
        open_bills = {}
        unpaid = (Payment.query.filter_by(tenant_id=tenant_id, paid=False)
                  .join(Customer, Customer.id == Payment.customer_id)
                  .filter(Customer.tenant_id == tenant_id, Customer.is_subscription_active.is_(True))
                  .order_by(Payment.customer_id, Payment.date, Payment.id))
        for payment in unpaid:
            pending_dates.add((payment.customer_id, payment.date))
            if not payment.pre_payment and not payment.is_refund:
                open_bills.setdefault(payment.customer_id, []).append(payment)

        reseller_dates = set(db.session.query(ResellerPayment.customer_id, ResellerPayment.date)
                             .filter_by(tenant_id=tenant_id, type='credit_added')
                             .filter(ResellerPayment.customer_id.isnot(None)))

        # Customers who were ever billed through a reseller (see the cursor
        # logic below for why this matters once they are independent again).
        once_reseller_billed = {cid for (cid,) in db.session.query(ResellerPayment.customer_id).filter(
            ResellerPayment.tenant_id == tenant_id, ResellerPayment.customer_id.isnot(None)).distinct()}

        for customer in customers:
            # Get the subscription plan for the customer
            subscription_plan = plans.get(customer.subscription_plan_id)
            if not subscription_plan:
                continue  # Skip if subscription plan is missing

            # Determine the last billed date or use the subscription start date.
            # Reseller-linked customers never get a Payment row (their charges go
            # to the reseller's balance instead). The cursor used to come from the
            # ResellerPayment ledger, but ledger rows created before customer_id was
            # added to that table (see bb63f05) have customer_id=NULL and are
            # invisible to a customer-scoped query -- for any customer whose
            # history predates that fix, the cursor fell back to
            # subscription_start_date and re-billed (and re-credited the reseller
            # for) every historical cycle again on every run.
            # customer.subscription_expiry_date doesn't have this problem: it's
            # unconditionally kept in lockstep with every reseller charge below
            # (and in renew/activate/create), so it's always "billed through"
            # regardless of what the ledger looks like, and is what those other
            # three call sites already use instead of the ledger.
            if customer.reseller_id:
                # subscription_expiry_date is tracked as the NEXT not-yet-billed
                # cycle date (it's set to next_billing_date *after* it's advanced
                # by one cycle, further down in this same loop) -- i.e. it's one
                # cycle ahead of "last billed date". Step it back by one cycle so
                # the "+1 cycle" below reconstructs the same next_billing_date
                # instead of skipping a cycle.
                if customer.subscription_expiry_date:
                    if subscription_plan.billing_cycle == 'monthly':
                        last_payment_date = customer.subscription_expiry_date - relativedelta(months=1)
                    elif subscription_plan.billing_cycle == 'yearly':
                        last_payment_date = customer.subscription_expiry_date - relativedelta(years=1)
                    else:
                        last_payment_date = customer.subscription_expiry_date
                else:
                    last_payment_date = customer.subscription_start_date
            else:
                last_payment_date = last_bill_dates.get(customer.id, customer.subscription_start_date)
                # A customer who left a reseller has cycles that were billed
                # to that reseller and so have no Payment row. Without this the
                # cursor falls back to their last own bill (or the start date)
                # and bills every one of those cycles again, to the customer.
                # subscription_expiry_date is the next not-yet-billed cycle.
                if customer.id in once_reseller_billed and customer.subscription_expiry_date:
                    step = {'monthly': relativedelta(months=1), 'yearly': relativedelta(years=1)}.get(
                        subscription_plan.billing_cycle)
                    if step is not None:
                        billed_through = customer.subscription_expiry_date - step
                        if billed_through > last_payment_date.replace(tzinfo=None):
                            last_payment_date = billed_through

            # Calculate the next billing date based on the billing cycle
            # Use relativedelta for more accurate month/year increments
            if subscription_plan.billing_cycle == 'monthly':
                next_billing_date = last_payment_date + relativedelta(months=1)
            elif subscription_plan.billing_cycle == 'yearly':
                next_billing_date = last_payment_date + relativedelta(years=1)
            else:
                continue # Skip if billing cycle is unrecognized


            # Generate missing payments until the current date
            bills = open_bills.get(customer.id, [])
            existing_count = len(bills)
            billed_dates = reseller_dates if customer.reseller_id else pending_dates
            while next_billing_date <= datetime.utcnow():
                # Calculate amount considering discount
                # Use subscription_plan.price directly as cost is removed
                amount_due = subscription_plan.price - (customer.discount or 0.0)
                if amount_due < 0:
                    amount_due = 0.0

                already_billed = (customer.id, next_billing_date) in billed_dates
                if amount_due > 0 and not already_billed:
                    if customer.reseller_id:
                        reseller = resellers.get(customer.reseller_id)
                        if reseller:
                            reseller.balance += amount_due
                            reseller_payment = ResellerPayment(
                                tenant_id=tenant_id,
                                reseller_id=reseller.id,
                                customer_id=customer.id,
                                amount=amount_due,
                                type='credit_added',
                                date=next_billing_date,
                                description=f'Billing cycle charge for customer {customer.name}'
                            )
                            db.session.add(reseller_payment)
                    else:
                        new_payment = Payment(
                            tenant_id=tenant_id,
                            customer_id=customer.id,
                            amount=amount_due,
                            paid=False,
                            date=next_billing_date,
                            pre_payment=False
                        )
                        db.session.add(new_payment)
                        bills.append(new_payment)
                        _maybe_create_customer_payment_link(new_payment, customer, notify_later=pending_notifications)
                        customer.balance -= amount_due

                # Move to the next billing cycle
                if subscription_plan.billing_cycle == 'monthly':
                    next_billing_date += relativedelta(months=1)
                elif subscription_plan.billing_cycle == 'yearly':
                    next_billing_date += relativedelta(years=1)
                customer.subscription_expiry_date = next_billing_date
                # The next pending check (or _open_bills) used to autoflush.
                # Keep one BalanceLog per cycle and refresh incremented balances.
                db.session.flush()

            # Legacy NULL pre_payment rows are open bills but not anchors,
            # so a newly generated bill can precede an existing one.
            if existing_count and len(bills) > existing_count:
                bills.sort(key=lambda bill: (bill.date, bill.id))
            apply_customer_balance_to_unpaid_payments(
                customer, notify_later=pending_notifications, bills=bills
            )
            db.session.flush()  # formerly the next plan lookup, including any split

        # Commit all changes to the database
        db.session.commit()
        # CLI and scheduler threads may have no running gevent hub.
        # Finish delivery in this job before the worker returns or exits.
        for send in pending_notifications:
            send()
    except Exception as e:
        db.session.rollback()
        print(f"Error generating missing payments: {str(e)}")


def generate_missing_salary_charges(tenant_id):
    """Accrue missing monthly salary charges for one tenant's active employees.
    Runs outside a request (scheduler), so every query/create is scoped by the
    explicit tenant_id. Mirrors generate_missing_payments's cadence logic."""
    try:
        employees = Employee.query.filter_by(tenant_id=tenant_id, active=True).all()

        for employee in employees:
            last_charge = SalaryCharge.query.filter_by(
                tenant_id=tenant_id, employee_id=employee.id, type='salary'
            ).order_by(SalaryCharge.date.desc()).first()
            last_date = last_charge.date if last_charge else employee.hire_date
            next_charge_date = last_date + relativedelta(months=1)

            while next_charge_date <= datetime.utcnow():
                period = (next_charge_date - relativedelta(months=1)).strftime('%Y-%m')
                # Cycles that ended before the employee was added / reactivated
                # are not back-paid, and a month that already has a salary
                # charge (e.g. entered by hand) is never charged twice.
                before_start = employee.accrual_start is not None and next_charge_date <= employee.accrual_start
                if employee.monthly_salary > 0 and not before_start and not SalaryCharge.query.filter_by(
                        tenant_id=tenant_id, employee_id=employee.id, type='salary', period=period).first():
                    new_charge = SalaryCharge(
                        tenant_id=tenant_id,
                        employee_id=employee.id,
                        type='salary',
                        amount=employee.monthly_salary,
                        # Accrued at the END of the month worked (hired Oct 1
                        # -> charged Nov 1), so the period is the month the
                        # salary is for, not the month the charge lands in.
                        period=period,
                        date=next_charge_date,
                        reason='Monthly salary accrual'
                    )
                    db.session.add(new_charge)
                    employee.balance += employee.monthly_salary
                next_charge_date += relativedelta(months=1)

        db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f"Error generating missing salary charges: {str(e)}")


def recalculate_estimated_profit(tenant_id):
    """Recompute the CURRENT month's estimated profit for one tenant from its
    currently active customers. Runs both from request handlers (called after
    their own commit, so a failure here never blocks the primary action) and
    from the scheduler, so it takes an explicit tenant_id and never calls
    tenant_query(). Never raises -- mirrors generate_missing_salary_charges's
    rollback+print pattern."""
    try:
        customers = Customer.query.filter_by(
            tenant_id=tenant_id, is_subscription_active=True
        ).with_entities(
            Customer.discount, Customer.cost_override,
            SubscriptionPlan.price, SubscriptionPlan.cost, SubscriptionPlan.billing_cycle,
        ).outerjoin(SubscriptionPlan, Customer.subscription_plan_id == SubscriptionPlan.id).all()

        estimated_income = 0.0
        estimated_cost = 0.0

        for discount, cost_override, price, cost, billing_cycle in customers:
            if billing_cycle is None:
                continue

            effective_price = max(0.0, price - (discount or 0.0))
            effective_cost = cost_override if cost_override is not None else cost

            if billing_cycle == 'monthly':
                factor = 1.0
            elif billing_cycle == 'yearly':
                factor = 1.0 / 12
            else:
                continue  # Unrecognized cycle: skip, matches generate_missing_payments

            estimated_income += effective_price * factor
            estimated_cost += effective_cost * factor

        month = datetime.utcnow().strftime('%Y-%m')

        # Payroll: a month's salary for every employee active this month and
        # hired before it ends -- what the business will owe for this month.
        next_month_start = (datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                            + relativedelta(months=1))
        estimated_payroll = float(db.session.query(func.coalesce(func.sum(Employee.monthly_salary), 0.0)).filter(
            Employee.tenant_id == tenant_id,
            Employee.active.is_(True),
            Employee.hire_date < next_month_start,
        ).scalar() or 0.0)

        estimate = MonthlyProfitEstimate.query.filter_by(tenant_id=tenant_id, month=month).first()
        if not estimate:
            estimate = MonthlyProfitEstimate(tenant_id=tenant_id, month=month)
            db.session.add(estimate)

        estimate.estimated_income = estimated_income
        estimate.estimated_cost = estimated_cost
        estimate.estimated_payroll = estimated_payroll
        estimate.estimated_profit = estimated_income - estimated_cost - estimated_payroll

        db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f"Error recalculating estimated profit: {str(e)}")


class ScheduledJobRun(db.Model):
    """Audit trail for the daily/interval scheduler jobs below -- when did
    'generate_missing_payments' etc last actually run, did it succeed, and
    (via _run_scheduled_job's advisory lock) was a concurrent fire skipped.

    Not tenant-scoped: these jobs iterate every tenant themselves, so a run
    is a single global event, same as ScheduledJobRun's sibling reference
    tables (Currency) rather than the per-tenant models above."""
    id = db.Column(db.Integer, primary_key=True)
    job_name = db.Column(db.String(50), nullable=False, index=True)
    status = db.Column(db.String(15), nullable=False, default='running')  # running/success/failed
    started_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    finished_at = db.Column(db.DateTime, nullable=True)
    error = db.Column(db.Text, nullable=True)


# How long ScheduledJobRun rows are kept. These jobs run at worst every 15
# minutes, so unbounded retention would grow this table forever against the
# 500 MB production storage cap (see NETWORK_AGENT_JOB_RETENTION_DAYS for the
# same concern elsewhere) -- 30 days is far more than enough to diagnose a
# recent bad deploy while keeping row count trivial.
SCHEDULED_JOB_RUN_RETENTION_DAYS = 30


def _prune_scheduled_job_runs():
    cutoff = datetime.utcnow() - timedelta(days=SCHEDULED_JOB_RUN_RETENTION_DAYS)
    ScheduledJobRun.query.filter(ScheduledJobRun.finished_at.isnot(None),
                                  ScheduledJobRun.finished_at < cutoff).delete()
    db.session.commit()


def _run_scheduled_job(job_name, fn):
    """Run one scheduled job body with cross-process duplicate protection and
    a durable audit trail. This is what `flask run-scheduled-job` and the
    /api/internal/scheduled-jobs/<name> HTTP route (both below) invoke.

    Root-cause context: these jobs used to run on an in-process APScheduler
    that fired immediately on import, in every process that imported app.py
    with RUN_SCHEDULER=1 -- not just one gunicorn worker among several, but
    also `flask db upgrade` and `flask create-superadmin` (both import this
    module too), and Render's zero-downtime deploy keeping the outgoing
    instance alive briefly alongside the incoming one. Any two of those
    running the same job at once against the same Postgres instance
    previously showed up as either a very slow run (both sides serializing
    on the same customer/payment row locks) or, worse, a boot that never
    produced another log line because the very first autoflushed UPDATE was
    stuck behind the other side's transaction. Moving to one-shot, externally
    triggered invocations (see the HTTP route below) removes most of those
    overlap windows, but not all: a retried or manually-repeated trigger for
    the *same* job can overlap a previous invocation. The session-level
    advisory lock must stay on one Postgres backend until explicit unlock,
    even as the job commits and returns ORM connections to the pool.

    SQLite (tests, and local dev without a Postgres DATABASE_URL) has no
    advisory locks, and a single-process SQLite setup can't have this race
    anyway, so this is a plain call to `fn()` there.
    """
    with app.app_context():
        is_postgres = db.engine.dialect.name == 'postgresql'
        with (db.engine.connect() if is_postgres else contextlib.nullcontext()) as lock_conn:
            if is_postgres:
                import zlib
                lock_key = zlib.crc32(job_name.encode()) & 0x7fffffff
                got_lock = lock_conn.execute(
                    db.text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key}
                ).scalar()
                if not got_lock:
                    logging.info(f"Scheduled job '{job_name}' is already running in another "
                                 f"process; skipping this fire.")
                    return

            try:
                if is_postgres:
                    # End the transaction without releasing the session-level lock.
                    lock_conn.commit()
                run = ScheduledJobRun(job_name=job_name, status='running', started_at=datetime.utcnow())
                db.session.add(run)
                db.session.commit()
                try:
                    fn()
                    run.status = 'success'
                except Exception as e:
                    db.session.rollback()
                    run = db.session.get(ScheduledJobRun, run.id)
                    run.status = 'failed'
                    run.error = str(e)[:2000]
                    logging.error(f"Scheduled job '{job_name}' failed: {e}")
                run.finished_at = datetime.utcnow()
                db.session.commit()
            finally:
                if is_postgres:
                    try:
                        lock_conn.execute(db.text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
                        lock_conn.commit()
                    except Exception:
                        # Pool rollback alone cannot release a session-level lock.
                        lock_conn.invalidate()
                        raise
        _prune_scheduled_job_runs()


def generate_missing_payments_with_context():
    with app.app_context():
        for t in Tenant.query.filter_by(status="active").all():
            generate_missing_payments(t.id)

def generate_missing_salary_charges_with_context():
    with app.app_context():
        for t in Tenant.query.filter_by(status="active").all():
            generate_missing_salary_charges(t.id)

def recalculate_all_estimated_profits_with_context():
    with app.app_context():
        for t in Tenant.query.filter_by(status="active").all():
            recalculate_estimated_profit(t.id)

def send_daily_whatsapp_keepalive(tenant_id):
    """Send a Meta-approved template to forwarding_mobile once a day. WhatsApp
    only opens a 24h customer-service session when the *user* messages the
    business, never the reverse, so this send by itself does not open
    anything -- it's the prompt for an auto-reply configured on
    forwarding_mobile's own device (outside this app) to reply back, which is
    what actually opens the session the raw text/media forward in the webhook
    handler depends on. See
    docs/superpowers/specs/2026-08-12-whatsapp-forwarding-keepalive.md."""
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'whatsapp'):
        return
    settings = WhatsAppSettings.query.filter_by(tenant_id=tenant_id).first()
    if not settings or settings.mode != 'api' or not settings.enabled:
        return
    if not (settings.forwarding_mobile and settings.access_token and settings.phone_number_id):
        return
    # Already sent today? The Cron Job that invokes this could be manually
    # re-triggered, or (before the Cron Job migration) the old in-process
    # scheduler re-fired on every restart -- without this check a repeat run
    # the same day would blast the template again.
    if (settings.last_forwarding_keepalive_sent_at
            and settings.last_forwarding_keepalive_sent_at.date() == datetime.utcnow().date()):
        return
    try:
        api_version = settings.api_version or 'v19.0'
        url = f'https://graph.facebook.com/{api_version}/{settings.phone_number_id}/messages'
        headers = {'Authorization': f'Bearer {settings.access_token}', 'Content-Type': 'application/json'}
        tmpl_name = settings.template_forward_keepalive or 'daily_checkin'
        tmpl_language = wa_messages.language_for(sys.modules[__name__], settings, tmpl_name) or 'en'
        to_phone = normalize_whatsapp_phone(settings.forwarding_mobile)

        def send_with_params(params):
            payload = {
                'messaging_product': 'whatsapp',
                'to': to_phone,
                'type': 'template',
                'template': {'name': tmpl_name, 'language': {'code': tmpl_language}}
            }
            if params:
                payload['template']['components'] = [
                    {'type': 'body', 'parameters': [{'type': 'text', 'text': p} for p in params]}
                ]
            return requests.post(url, json=payload, headers=headers, timeout=10)

        # The approved template's exact placeholder count isn't known ahead of
        # time -- this often reuses an existing alert template (e.g.
        # customer_reply_alert) rather than a dedicated one. Try progressively
        # fewer body parameters, same fallback shape already proven for the
        # per-message forward before commit 72d6316, just with generic values
        # since this ping isn't tied to any one customer.
        res = None
        for params in (["Daily Check-in", "System", "daily ping"], ["System", "daily ping"], ["daily ping"], None):
            res = send_with_params(params)
            if res.ok:
                break
            logging.warning(f"Keep-alive template '{tmpl_name}' failed with params={params}: {res.status_code} {res.text}")

        if res.ok:
            settings.last_forwarding_keepalive_sent_at = datetime.utcnow()
            db.session.commit()
            logging.info(f"Sent daily WhatsApp keep-alive template '{tmpl_name}' to forwarding_mobile for tenant {tenant_id}.")
        else:
            logging.warning(f"Daily WhatsApp keep-alive template '{tmpl_name}' failed for tenant {tenant_id} after all parameter-count fallbacks exhausted.")
    except Exception as e:
        logging.error(f"Error sending daily WhatsApp keep-alive for tenant {tenant_id}: {e}")

def send_daily_whatsapp_keepalive_with_context():
    with app.app_context():
        for t in Tenant.query.filter_by(status="active").all():
            send_daily_whatsapp_keepalive(t.id)

# --- Read-only status sync against a customer's upstream portal account.
# Dispatches by UpstreamProvider.product: PROradius (Terra, Northern -- see
# docs/superpowers/specs/2026-08-22-upstream-status-sync-design.md) or
# Krypton (MyISP, Smart Networks, Wise-ISP -- see
# docs/superpowers/specs/2026-08-23-krypton-upstream-status-sync-design.md).
# Never clicks anything on the portal. Two callers as of Phase 3: the
# staff-triggered manual route (sync_customer_upstream_status below), and the
# opt-in scheduled automation job (auto_sync_upstream_status_for_tenant) --
# both use the shared semaphore so the concurrency
# limit applies no matter which one is calling.
#
# Phase 3: caps concurrent Playwright/Chromium sessions -- previously
# unlimited, which a prior audit flagged as a real memory-exhaustion risk
# on a shared instance (each headless Chromium is ~150-300MB RSS). Serialized
# to 1 by default (never more than one running at once); raise only after
# confirming real memory headroom on the actual host. Process-local only --
# a threading.Semaphore doesn't coordinate across gunicorn worker PROCESSES,
# but that's fully sufficient for the current single-worker default
# deployment (see DEPLOY.md); scaling to multiple workers later would need
# a cross-process mechanism (e.g. a Postgres advisory lock) instead of this.
#
# Defined here (alongside the other scheduled jobs), not next to the manual
# route further down -- historical: this used to be a hard import-time
# ordering requirement (scheduler.add_job(func=...) evaluated its argument
# immediately), which no longer applies now that each job runs via a
# `flask run-scheduled-job` CLI invocation (see _SCHEDULED_JOBS below). Left
# in place since there's no need to move it.
_UPSTREAM_SYNC_CONCURRENCY_LIMIT = 1
_upstream_sync_semaphore = threading.Semaphore(_UPSTREAM_SYNC_CONCURRENCY_LIMIT)
# A human waiting on the manual-trigger button shouldn't hang indefinitely
# behind other syncs -- fail fast with a clear, retryable message well
# inside gunicorn's 120s request timeout. The scheduled job (no HTTP client
# waiting) blocks with no timeout instead -- see block=True below.
_UPSTREAM_SYNC_ACQUIRE_TIMEOUT_SECONDS = 30

# Separate from _upstream_sync_semaphore above, deliberately: keeping them
# independent means the OLT path never touches the already-tested upstream
# concurrency code. The reason for gating at all is narrower than the
# upstream one -- an SNMP walk is cheap in memory (no Chromium), but it is not
# instant and this OLT does time out under sustained walking, so checks are
# serialized per process rather than piling onto one device.
_OLT_CHECK_CONCURRENCY_LIMIT = 1
_olt_check_semaphore = threading.Semaphore(_OLT_CHECK_CONCURRENCY_LIMIT)
_OLT_CHECK_ACQUIRE_TIMEOUT_SECONDS = 30
_onu_inventory = vsol_olt.OnuInventoryCache()


def _get_olt_status_core(device, block=True, timeout=None):
    """The actual OLT walk, gated by the concurrency semaphore above.
    Returns (ok, result) in the same shape as vsol_olt.get_olt_status."""
    acquired = _olt_check_semaphore.acquire(blocking=block, timeout=timeout)
    if not acquired:
        return False, 'Too many OLT checks already in progress -- try again shortly.'
    try:
        return _onu_inventory.refresh(device)
    finally:
        _olt_check_semaphore.release()


def _get_cpe_locations_core(device, block=True, timeout=None):
    """Serialize FDB and ifName walks with status checks even on a cache hit."""
    acquired = _olt_check_semaphore.acquire(blocking=block, timeout=timeout)
    if not acquired:
        return False, 'Too many OLT checks already in progress -- try again shortly.'
    try:
        return _onu_inventory.locate(device)
    finally:
        _olt_check_semaphore.release()


def _sync_customer_upstream_status_core(customer, provider, block=True, timeout=None):
    """The actual portal check, gated by the concurrency semaphore above.
    Returns (ok, result) in the same shape as
    upstream_portal[_krypton].get_subscriber_status."""
    acquired = _upstream_sync_semaphore.acquire(blocking=block, timeout=timeout)
    if not acquired:
        return False, 'Too many upstream syncs already in progress -- try again shortly.'
    try:
        if provider.product == 'krypton':
            return upstream_portal_krypton.get_subscriber_status(provider, customer.upstream_username)
        return upstream_portal.get_subscriber_status(provider, customer.upstream_username)
    finally:
        _upstream_sync_semaphore.release()


# --- Phase 3: opt-in scheduled automation for the sync above. Off by default
# per tenant (BusinessSettings.upstream_sync_automation_enabled) -- a
# deliberate beta/opt-in rollout, not default-on for everyone, given the
# upstream-portal scrapers' documented fragility. Read-only, same as the
# manual route: never suspends/unsuspends anything, only refreshes
# upstream_last_status/upstream_actual_expiry.
_UPSTREAM_AUTO_SYNC_MIN_INTERVAL = timedelta(hours=20)
_UPSTREAM_AUTO_SYNC_BATCH_SIZE = 25


def auto_sync_upstream_status_for_tenant(tenant_id):
    """Skips any customer synced within the last _UPSTREAM_AUTO_SYNC_MIN_INTERVAL,
    so a manual re-trigger landing close to this job's own daily Cron Job run
    (or, historically, the old in-process scheduler's restart-driven re-fires)
    doesn't re-sync the same customer many times in one day.
    Routes bounded provider batches through the shared semaphore,
    so the Playwright concurrency limit applies here exactly as it does for
    the manual button. Never raises -- one customer's failure (portal down,
    timeout) doesn't stop the rest of this tenant's customers, and one
    tenant's failure doesn't stop the next tenant (see the _with_context
    wrapper below)."""
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'upstream_sync'):
        return
    settings = BusinessSettings.query.filter_by(tenant_id=tenant_id).first()
    if not settings or not settings.upstream_sync_automation_enabled:
        return
    cutoff = datetime.utcnow() - _UPSTREAM_AUTO_SYNC_MIN_INTERVAL
    customers = Customer.query.filter(
        Customer.tenant_id == tenant_id,
        Customer.upstream_provider_id.isnot(None),
        Customer.upstream_username.isnot(None),
    ).filter(
        db.or_(Customer.upstream_last_synced_at.is_(None), Customer.upstream_last_synced_at < cutoff)
    ).all()
    # Snapshot plain values before rollback expires ORM objects. No lazy loads
    # (and therefore no pooled DB connection) may occur during browser work.
    grouped = {}
    for customer in customers:
        grouped.setdefault(customer.upstream_provider_id, []).append(
            (customer.id, customer.upstream_username))
    providers = {
        provider.id: SimpleNamespace(
            id=provider.id, product=provider.product,
            portal_url=provider.portal_url, portal_username=provider.portal_username,
            portal_password=provider.portal_password)
        for provider in UpstreamProvider.query.filter(
            UpstreamProvider.tenant_id == tenant_id,
            UpstreamProvider.id.in_(list(grouped)),
        ).all()
    }
    db.session.rollback()
    for provider_id, linked_customers in grouped.items():
        provider = providers.get(provider_id)
        if provider is None:
            continue
        adapter = upstream_portal_krypton if provider.product == 'krypton' else upstream_portal
        for offset in range(0, len(linked_customers), _UPSTREAM_AUTO_SYNC_BATCH_SIZE):
            chunk = linked_customers[offset:offset + _UPSTREAM_AUTO_SYNC_BATCH_SIZE]
            try:
                # Same browser cap as manual sync, released between chunks.
                _upstream_sync_semaphore.acquire()
                try:
                    results = adapter.get_subscriber_statuses(
                        provider, [username for _, username in chunk])
                finally:
                    _upstream_sync_semaphore.release()
                for customer_id, username in chunk:
                    ok, result = results[username]
                    if not ok:
                        logging.warning(f"Auto-sync failed for customer {customer_id} (tenant {tenant_id}): {result}")
                        continue
                    customer = Customer.query.filter_by(id=customer_id, tenant_id=tenant_id).first()
                    # A manual edit while scraping must not apply another link's result.
                    if (customer is None or customer.upstream_provider_id != provider_id
                            or customer.upstream_username != username):
                        continue
                    customer.upstream_last_status = result['status']
                    if result['expiry'] is not None:
                        customer.upstream_actual_expiry = result['expiry']
                    customer.upstream_last_synced_at = datetime.utcnow()
                db.session.commit()
            except Exception as e:
                logging.error(f"Auto-sync error for provider {provider_id} (tenant {tenant_id}): {e}")
            finally:
                db.session.rollback()
            # Give waiting manual requests a chance before reacquiring the slot.
            time.sleep(0)


def auto_sync_upstream_status_with_context():
    with app.app_context():
        for t in Tenant.query.filter_by(status="active").all():
            # One read of the whole list feeds the dashboard's cost summary and
            # refreshes most customers' status, so the loop below only looks up
            # the ones the list didn't have.
            upstream_costs.read_lists_for_tenant(sys.modules[__name__], t.id)
            auto_sync_upstream_status_for_tenant(t.id)


# --- Self-serve Pro plan via Whish: renewal reminder + grace-period revert.
# See docs/superpowers/specs/2026-08-26-whish-self-serve-billing-design.md.
# Whish has no auto-renew -- this is what keeps a lapsed Pro plan from
# silently staying Pro forever, and what nudges a tenant to pay again before
# that happens. Defined here, not near the checkout/callback routes further
# down -- historical placement from when scheduler.add_job(func=...)
# evaluated its argument at import time; no longer a hard requirement now
# that each job runs via a `flask run-scheduled-job` CLI invocation (see
# _SCHEDULED_JOBS below), but left in place since there's no need to move it.
_PRO_PLAN_REMINDER_WINDOW = timedelta(days=5)
_PRO_PLAN_GRACE_PERIOD = timedelta(days=3)


def check_pro_plan_expirations_for_tenant(tenant_id):
    """Send the once-per-cycle reminder email inside the reminder window, and
    revert plan='free' once the grace period has fully elapsed. Per-tenant
    exceptions are caught and isolated by the caller
    (check_pro_plan_expirations_with_context), not by this function itself
    -- so one tenant's email/DB failure doesn't stop the rest of the daily
    job, matching this file's established pattern for every other daily job."""
    tenant = db.session.get(Tenant, tenant_id)
    if not tenant or tenant.plan != 'pro' or not tenant.plan_expires_at:
        return
    now = datetime.utcnow()

    if now > tenant.plan_expires_at + _PRO_PLAN_GRACE_PERIOD:
        tenant.plan = 'free'
        tenant.plan_expires_at = None
        tenant.plan_expiry_reminder_sent_at = None
        db.session.commit()
        return

    if now >= tenant.plan_expires_at - _PRO_PLAN_REMINDER_WINDOW and not tenant.plan_expiry_reminder_sent_at:
        settings = BusinessSettings.query.filter_by(tenant_id=tenant.id).first()
        to_email = settings.email if settings and settings.email else None
        if to_email:
            try:
                email_util.send(
                    to_email, "servicesBills: your Pro plan is expiring soon",
                    f"Your ServiceBills Pro plan expires on {tenant.plan_expires_at.strftime('%Y-%m-%d')}. "
                    f"Renew from the Billing page to keep uninterrupted access.",
                )
            except Exception as e:
                logging.warning(f"Pro-plan renewal reminder email failed for tenant {tenant_id}: {e}")
        tenant.plan_expiry_reminder_sent_at = now
        db.session.commit()


def check_pro_plan_expirations_with_context():
    with app.app_context():
        for t in Tenant.query.filter_by(plan='pro').all():
            try:
                check_pro_plan_expirations_for_tenant(t.id)
            except Exception as e:
                db.session.rollback()
                logging.error(f"Pro-plan expiration check failed for tenant {t.id}: {e}")


# --- Scheduled ONU/CPE-location freshness for agent-mode tenants ------------
# See docs/superpowers/specs/2026-09-17-network-tree-scheduled-freshness-design.md.
# The Network Tree page's own client-side auto-refresh only runs while
# someone has the page open, and its CPE-location write only for admin/
# finance viewers -- this keeps both fresh for agent-mode tenants regardless
# of who (if anyone) is looking.
NETWORK_FRESHNESS_OPERATIONS = ('olt_status', 'cpe_locations', 'device_health')
# What the scheduled job asks of each device type. The CCR's device_health
# was added for offline alerts -- before that the CCR was only ever checked
# on a manual Check Now, so it could be down for days unnoticed.
NETWORK_FRESHNESS_BY_DEVICE_TYPE = {
    'vsol_olt': ('olt_status', 'cpe_locations'),
    'mikrotik_ccr': ('device_health',),
}


def refresh_agent_mode_network_status_for_tenant(tenant_id):
    """Check the agent's heartbeat (offline alert, see
    _check_agent_heartbeat_alert), then enqueue a fresh olt_status +
    cpe_locations job for every OLT and a device_health job for every CCR this
    tenant owns, skipping a device+operation pair that already has a
    pending/claimed job outstanding -- an agent offline for a while (or this
    job's own Cron Job overlapping itself, e.g. a slow run still going when
    the next 15-minute tick fires) must not accumulate an unbounded backlog
    of duplicate jobs. A no-op for
    a tenant not in 'agent' mode: _create_scheduled_device_job's own
    offline check would refuse anyway, but skipping the query entirely here
    avoids the wasted work for direct-mode tenants on every 15-minute tick.

    An "outstanding" job is given the same lazy-expiry chance any
    human-polled job already gets (_expire_job_if_stale) before it blocks a
    fresh one: nobody ever polls a scheduler-created job the way a human's
    browser polls one it created, so without this an agent that claimed a
    job and then never reported back (a network blip on its result-POST, a
    power cut, a restart) would wedge this device+operation out of ever
    getting a fresh check again, forever.

    Each device's work is isolated in its own try/except so one device's
    failure does not abort the rest of this tenant's devices -- refresh_
    agent_mode_network_status_with_context already does the same at the
    tenant level, above this."""
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'network'):
        return
    settings = BusinessSettings.query.filter_by(tenant_id=tenant_id).first()
    if not settings or settings.network_access_mode != 'agent':
        return
    _prune_scheduled_agent_jobs(tenant_id)
    _prune_network_alert_events(tenant_id)
    db.session.commit()
    # Before any job is queued: when the agent is gone nothing below can run,
    # and this is the only place that notices.
    try:
        _check_agent_heartbeat_alert(tenant_id)
    except Exception as e:
        db.session.rollback()
        logging.error(f"Agent heartbeat alert check failed for tenant {tenant_id}: {e}")
    devices = NetworkDevice.query.filter(
        NetworkDevice.tenant_id == tenant_id,
        NetworkDevice.device_type.in_(tuple(NETWORK_FRESHNESS_BY_DEVICE_TYPE)),
    ).order_by(NetworkDevice.id).all()
    created = 0
    for device in devices:
        try:
            for operation in NETWORK_FRESHNESS_BY_DEVICE_TYPE[device.device_type]:
                outstanding = find_outstanding_job(tenant_id, device.id, operation)
                if outstanding:
                    continue
                # Commit tenant-wide maintenance with the first job of this refresh.
                job, error = _create_scheduled_device_job(
                    device, operation, run_tenant_maintenance=(created == 0))
                if error:
                    logging.warning(
                        f"Scheduled {operation} for device {device.id} (tenant {tenant_id}) "
                        f"not created: {error}")
                elif job:
                    created += 1
        except Exception as e:
            db.session.rollback()
            logging.error(f"Scheduled network freshness refresh failed for device {device.id} (tenant {tenant_id}): {e}")
    # Persist lazy expiry and release lookup locks even when every job was
    # reused (and no job-creation commit ran).
    db.session.commit()
    if created:
        logging.info(f"Scheduled network freshness: created {created} job(s) for tenant {tenant_id}")


def refresh_agent_mode_network_status_with_context():
    with app.app_context():
        for t in Tenant.query.filter_by(status="active").all():
            try:
                refresh_agent_mode_network_status_for_tenant(t.id)
            except Exception as e:
                db.session.rollback()
                logging.error(f"Scheduled network freshness refresh failed for tenant {t.id}: {e}")


# --- Trigger mechanism for the jobs above --------------------------------
# These used to run on an in-process APScheduler (BackgroundScheduler) that
# started and fired every job immediately on import. That was fragile in a
# multi-process deployment: every gunicorn worker -- and `flask db upgrade`,
# and `flask create-superadmin`, since both also import this module -- got
# its own scheduler and independently re-fired every job. On one real deploy
# that produced a boot that hung for minutes on a Postgres row lock, and on
# the retry the same job running four times in ~100 seconds.
#
# There is no in-process scheduler or dedicated Render service for this
# anymore. Each job is triggered externally, by GitHub Actions' free
# `schedule:` cron (see .github/workflows/scheduled-jobs.yml), which POSTs to
# /api/internal/scheduled-jobs/<name> below on the already-running web
# service -- no standing Render Cron Job instances to pay for or create by
# hand (an earlier version of this fix used Render Cron Jobs directly, but
# each one carries its own $1/month minimum regardless of actual usage,
# which stopped being worth it once it was seven of them). `flask
# run-scheduled-job <name>` (below) runs the same thing locally/manually.
# See DEPLOY.md's "Scheduled jobs" section.
#
# _run_scheduled_job's Postgres advisory lock still matters here: a retried
# or manually-repeated GitHub Actions run for the *same* job can still
# genuinely overlap a still-running previous trigger, so the lock is what
# stops that overlap from double-processing the same customer/payment rows,
# not anything about the trigger mechanism itself.
def whatsapp_connection_health_with_context():
    """Hourly: re-check every live automatic (Embedded Signup) WhatsApp
    connection so a revoked token shows "Needs attention" within the hour
    (SC-005) even when no webhook said so. Manual tenants are not polled, except
    that every tenant's message wordings still in review are looked up."""
    with app.app_context():
        wa_connect.run_health_checks(sys.modules[__name__])
        wa_messages.check_pending(sys.modules[__name__])


@contextlib.contextmanager
def _acting_as_tenant(tenant_id):
    """Run tenant_query()-based code (the Cash Flow report) for `tenant_id`
    outside that tenant's own request -- the nightly job has no JWT. Inside a
    request already carrying that tenant's token nothing changes; otherwise a
    short-lived token for it is attached to a throwaway request context that
    reuses the current app context, so the DB session is shared (the same
    pattern as mcp_tools.call_api)."""
    try:
        same = has_request_context() and get_jwt().get('tenant_id') == tenant_id
    except Exception:
        same = False
    if same:
        yield
        return
    token = create_access_token(identity='books', additional_claims={'role': 'system', 'tenant_id': tenant_id},
                                expires_delta=timedelta(minutes=5))
    with app.test_request_context('/', headers={'Authorization': f'Bearer {token}'}):
        verify_jwt_in_request()
        yield


def _ledger_start_day(settings, now=None):
    """The tenant's own local date of `now` (naive = UTC), never the request's."""
    zone = _zone_for(settings)
    if now is None:
        return datetime.now(zone).date()
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(zone).date()


def _ledger_write_starting_point(tenant_id, start_day):
    """The starting point: every existing record's desired lines in its
    current state, one LedgerStartLine per line (unnetted, with its day). A
    record with no lines at all (an unpaid prepayment, a zero amount, a day
    close with no difference) gets one zero-amount marker row
    (ledger.START_MARKER), so a later edit still counts as fixing a record
    from before the books. Loaded in id-ordered chunks so a large tenant does
    not hold every record at once.

    Returns {'cash': x, 'whish': y}: the Cash / Whish lines dated after
    start_day (records that exist now but move money on a later day)."""
    future = {'cash': 0.0, 'whish': 0.0}
    local_day, _ = _ledger_context(tenant_id)
    session = db.session
    table = LedgerStartLine.__table__
    known = set(session.identity_map.keys())  # the caller's own objects stay attached
    for model, kind in _LEDGER_MODELS.items():
        last = 0
        while True:
            with session.no_autoflush:
                chunk = (model.query.filter(model.tenant_id == tenant_id, model.id > last)
                         .order_by(model.id).limit(1000).all())
            if not chunk:
                break
            rows = []
            for rec in chunk:
                lines = _books.desired_lines(kind, rec, local_day)
                if not lines:
                    rows.append({'tenant_id': tenant_id, 'source_type': kind, 'source_id': rec.id,
                                 'account_key': _books.START_MARKER, 'party_type': None,
                                 'party_id': None, 'amount': 0.0, 'day': start_day})
                for l in lines:
                    rows.append({'tenant_id': tenant_id, 'source_type': kind, 'source_id': rec.id,
                                 'account_key': l.account_key, 'party_type': l.party_type,
                                 'party_id': l.party_id, 'amount': round(float(l.amount), 4),
                                 'day': l.day})
                    if l.account_key in future and l.day is not None and l.day > start_day:
                        future[l.account_key] += float(l.amount)
            last = chunk[-1].id
            if rows:
                session.execute(table.insert(), rows)
            for rec in chunk:
                if db.inspect(rec).identity_key not in known:
                    session.expunge(rec)
    return {k: round(v, 4) for k, v in future.items()}


def _start_books_isolation(dialect_name):
    """Execution options for start_books' transaction: one REPEATABLE READ
    snapshot on Postgres, so the party balances, the Cash Flow figures and
    the starting-point records are all read as of the same moment (under
    READ COMMITTED a write committed between those reads would land in one
    and not the other -- a silent, permanent drift). SQLite runs one writer
    at a time anyway: nothing to set."""
    if dialect_name == 'postgresql':
        return {'isolation_level': 'REPEATABLE READ'}
    return None


def start_books(tenant_id, now=None):
    """Start the tenant's books (spec "Starting the books (cut-over)"), in the
    caller's transaction -- the caller commits. Idempotent: an already started
    tenant's LedgerState is returned untouched.

    1. the chart of accounts;
    2. the opening entry, dated start_day (the tenant's own local date of
       `now`): every party's non-zero stored balance and Cash / Whish at the
       Cash Flow running balance, each against Opening balances. Cash / Whish
       are the Cash Flow page's closing figures for start_day itself, i.e.
       the day before's close plus what already moved today: every record
       existing now is in the starting point, so a movement earlier on the
       start day must already be inside the opening (else the books' Cash
       would trail the Cash Flow page by it for good). No opening balance on
       that page: 0, and last_check['cash_opening_unknown'] = True;
    3. the starting point (LedgerStartLine rows) for every existing record;
    4. the LedgerState row.

    The opening entry's party lines are not counted by the safety net: they
    restate balances, they do not change them.

    Consistency: on Postgres the whole start is one REPEATABLE READ snapshot
    (_start_books_isolation), so it must begin a fresh transaction -- the
    caller commits or rolls back first (the route and ledger_nightly do);
    with a transaction already open it raises RuntimeError. The isolation
    level is the connection's for this transaction only: SQLAlchemy resets
    it when the connection goes back to the pool at commit / rollback. A
    snapshot still cannot see another transaction that is in flight across
    the start and commits after it: its balance change is in neither the
    opening nor the starting point, and its records post nothing (they were
    new before the books started). The nightly check (task 6) is what
    reports such a gap."""
    session = db.session
    options = _start_books_isolation(db.engine.dialect.name)
    if options:
        if session().in_transaction():  # the real Session: db.session raised AttributeError here
            raise RuntimeError("start_books needs a fresh transaction: commit or roll back first")
        session.connection(execution_options=options)
    state = session.get(LedgerState, tenant_id)
    if state is not None:
        return state
    with session.no_autoflush:
        settings = BusinessSettings.query.filter_by(tenant_id=tenant_id).order_by(BusinessSettings.id).first()
    start_day = _ledger_start_day(settings, now)

    # 4 first: a second start racing this one blocks on the primary key.
    state = LedgerState(tenant_id=tenant_id, start_day=start_day, started_at=datetime.utcnow())
    session.add(state)
    session.flush()

    # 1. Chart of accounts (only what is missing).
    with session.no_autoflush:
        have = set(session.execute(db.select(LedgerAccount.key)
                                   .where(LedgerAccount.tenant_id == tenant_id)).scalars())
    rows = [{'tenant_id': tenant_id, 'key': key, 'number': number, 'name': name, 'type': type_,
             'party_type': party_type}
            for key, number, name, type_, party_type in _books.CHART if key not in have]
    if rows:
        session.execute(LedgerAccount.__table__.insert(), rows)
    # Caches that saw this tenant as not started / without accounts are stale now.
    session.info.setdefault('ledger_started', {})[tenant_id] = state
    session.info.get('ledger_accounts', {}).pop(tenant_id, None)

    # 3. Starting point (before the opening: Cash / Whish need its future-dated lines).
    future = _ledger_write_starting_point(tenant_id, start_day)

    # 2. Opening entry.
    items = []
    for model, party_type in _LEDGER_PARTY_TYPES.items():
        with session.no_autoflush:
            parties = session.execute(
                db.select(model.id, model.balance).where(model.tenant_id == tenant_id)
                .order_by(model.id)).all()
        for pid, balance in parties:
            balance = round(float(balance or 0), 4)
            if abs(balance) >= 0.005:
                items.append(('Opening balances', None,
                              _books.balance_delta_to_lines(party_type, pid, balance, start_day,
                                                            against='opening')))
    with _acting_as_tenant(tenant_id):
        flow = _cash_flow_for_day(start_day, settings)
    unknown = flow.get('cash_end') is None or flow.get('whish_end') is None
    for key, value in (('cash', flow.get('cash_end')), ('whish', flow.get('whish_end'))):
        # Money a record moves after start_day is in the starting point (never
        # posted) but reaches the Cash Flow page only on its own day: include
        # it now, or the books would trail that page from then on.
        amount = round(float(value or 0) + future[key], 4)
        if abs(amount) >= _LEDGER_EPS:
            items.append(('Opening balances', None, [
                _books.Line(key, None, None, amount, start_day),
                _books.Line('opening', None, None, -amount, start_day)]))
    if items:
        posted = session.info.get('ledger_party_posted')
        before = dict(posted) if posted else None
        _post_line_groups(tenant_id, 'opening', items, who=_ledger_who())
        # Restating a balance is not a change of it: keep these lines out of
        # what the safety net compares with this transaction's balance changes.
        if before:
            session.info['ledger_party_posted'] = before
        else:
            session.info.pop('ledger_party_posted', None)
        state.opening_entry_id = session.info['ledger_entries'][(tenant_id, 'opening', start_day)]['id']
    if unknown:
        state.last_check = json.dumps({'cash_opening_unknown': True})
    session.flush()
    return state


def _ledger_state_json(state):
    check = None
    if state.last_check:
        try:
            check = json.loads(state.last_check)
        except ValueError:
            check = None
    return {
        'tenant_id': state.tenant_id,
        'started_at': state.started_at.strftime('%Y-%m-%dT%H:%M:%SZ') if state.started_at else None,
        'start_day': state.start_day.isoformat() if state.start_day else None,
        'opening_entry_id': state.opening_entry_id,
        'last_check_at': state.last_check_at.strftime('%Y-%m-%dT%H:%M:%SZ') if state.last_check_at else None,
        'last_check': check,
    }


@app.route('/api/books/start', methods=['POST'])
@jwt_required()
@admin_required()
def start_books_route():
    """Start this business's books now (admin). Idempotent; a start racing
    another (the nightly job) returns the state the winner created."""
    tenant_id = current_tenant_id()
    db.session.commit()  # start_books needs a fresh transaction (its snapshot)
    try:
        state = start_books(tenant_id)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        state = db.session.get(LedgerState, tenant_id)
        if state is None:
            raise
    return jsonify(_ledger_state_json(state)), 200


# Cash-basis profit (spec "What 'the books and the reports agree' means"):
# which side of a money line's entry an account is on. Income side: the
# customer / reseller control accounts plus the accounts a bill or discount
# pairs them with, so a bill booked in the same entry as its receipt nets to
# nothing inside the side (the posting rule nets per account, so the receipt's
# counter-line may already have been merged into the bill's). Cost side
# likewise: a payable and the expense it pays for. Everything else (Cash /
# Whish transfers, money_in, opening, over_short, corrections) is neither.
_BOOKS_INCOME_SIDE = frozenset(('customers', 'resellers', 'income_subscriptions', 'income_resellers',
                                'discounts'))
_BOOKS_COST_SIDE = frozenset(('upstream', 'suppliers', 'salaries'))


def _books_profit_side(key):
    if key in _BOOKS_INCOME_SIDE:
        return 'income'
    if key in _BOOKS_COST_SIDE or key.startswith('expense:') or key.startswith('cost_'):
        return 'cost'
    return None


def _month_bounds(month):
    """('YYYY-MM') -> (first day, last day)."""
    first = datetime.strptime(month, '%Y-%m').date()
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first, nxt - timedelta(days=1)


def _books_cash_basis_profit(tenant_id, month, from_day=None):
    """Cash-basis profit of `month` ('YYYY-MM') worked out from the books:
    for every Cash / Whish line in the month (from `from_day` on, when given)
    follow its entry's other lines -- per record, i.e. per (entry, source) --
    and count money against the income side as income, against the cost side
    as cost; transfers, money_in, opening and over_short are neither. Opening
    entries are skipped. Returns income - cost. Reads only."""
    first, last = _month_bounds(month)
    if from_day is not None and from_day > first:
        first = from_day
    if first > last:
        return 0.0
    keys = dict(db.session.execute(db.select(LedgerAccount.id, LedgerAccount.key)
                                   .where(LedgerAccount.tenant_id == tenant_id)).all())
    money_ids = [aid for aid, key in keys.items() if key in ('cash', 'whish')]
    if not money_ids:
        return 0.0
    with_money = (db.select(JournalLine.entry_id).distinct()
                  .where(JournalLine.tenant_id == tenant_id, JournalLine.account_id.in_(money_ids),
                         JournalLine.entry_date >= first, JournalLine.entry_date <= last))
    rows = db.session.execute(
        db.select(JournalLine.entry_id, JournalLine.source_type, JournalLine.source_id, JournalLine.account_id,
                  func.sum(JournalLine.debit - JournalLine.credit))
        .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
        .where(JournalLine.tenant_id == tenant_id, JournalEntry.kind != 'opening',
               JournalLine.entry_id.in_(with_money))
        .group_by(JournalLine.entry_id, JournalLine.source_type, JournalLine.source_id,
                  JournalLine.account_id)).all()
    groups = {}
    for entry_id, stype, sid, account_id, net in rows:
        g = groups.setdefault((entry_id, stype, sid), {'money': 0.0, 'income': 0.0, 'cost': 0.0})
        key = keys.get(account_id, '')
        side = 'money' if key in ('cash', 'whish') else _books_profit_side(key)
        if side:
            g[side] += float(net or 0)
    profit = 0.0
    for g in groups.values():
        if abs(g['money']) >= _LEDGER_EPS:
            # Money in against the income side credits it (-), money out to
            # the cost side debits it (+): profit = -(income + cost).
            profit -= g['income'] + g['cost']
    return round(profit, 4)


def _books_utc_stamp(dt):
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ') if dt else None


def run_books_check(tenant_id):
    """The nightly books check (spec "Nightly check" and "What 'the books
    and the reports agree' means"). Compares the books with the stored party
    balances, the Cash Flow page's closing Cash / Whish for today and the
    Finance page's monthly profit; stores the result as JSON in
    LedgerState.last_check (keeping start_books' cash_opening_unknown flag)
    and returns it. Writes nothing else: no journal line, no balance, no
    estimate. A tenant whose books have not started gets {}.

    Profit months run from start_day's month to the current month. The first
    month is compared from the day AFTER start_day on both sides: records
    from earlier on start_day are inside the opening entry (not posted), so
    the books cannot cover start_day the way the report does."""
    session = db.session
    with session.no_autoflush:
        state = session.get(LedgerState, tenant_id)
        if state is None:
            return {}
        settings = BusinessSettings.query.filter_by(tenant_id=tenant_id).order_by(BusinessSettings.id).first()
        today = _ledger_start_day(settings)
        accounts = dict(session.execute(db.select(LedgerAccount.key, LedgerAccount.id)
                                        .where(LedgerAccount.tenant_id == tenant_id)).all())

        unbalanced = [eid for (eid,) in session.execute(
            db.select(JournalLine.entry_id).where(JournalLine.tenant_id == tenant_id)
            .group_by(JournalLine.entry_id)
            .having(func.abs(func.sum(JournalLine.debit - JournalLine.credit)) >= 0.005)
            .order_by(JournalLine.entry_id)).all()]

        books_party = {(pt, pid): float(total or 0) for pt, pid, total in session.execute(
            db.select(JournalLine.party_type, JournalLine.party_id,
                      func.sum(JournalLine.debit - JournalLine.credit))
            .where(JournalLine.tenant_id == tenant_id, JournalLine.party_type.isnot(None))
            .group_by(JournalLine.party_type, JournalLine.party_id)).all()}
        mismatches = []
        for model, party_type in _LEDGER_PARTY_TYPES.items():
            seen = set()
            for pid, name, balance in session.execute(
                    db.select(model.id, model.name, model.balance)
                    .where(model.tenant_id == tenant_id).order_by(model.id)).all():
                seen.add(pid)
                stored = round(float(balance or 0), 2)
                books = round(_books.party_balance_from_books(party_type, books_party.get((party_type, pid), 0.0)), 2)
                if abs(stored - books) >= 0.005:
                    mismatches.append({'party_type': party_type, 'party_id': pid, 'name': name,
                                       'stored': stored, 'books': books})
            # Lines for a party whose row is gone (a deleted customer's are
            # moved to Balance corrections, so these should net to 0).
            for (pt, pid), total in sorted(books_party.items(), key=lambda kv: kv[0][1] or 0):
                if pt != party_type or pid in seen:
                    continue
                books = round(_books.party_balance_from_books(party_type, total), 2)
                if abs(books) >= 0.005:
                    mismatches.append({'party_type': party_type, 'party_id': pid, 'name': None,
                                       'stored': 0.0, 'books': books})

        def books_money(key):
            if key not in accounts:
                return 0.0
            total = session.execute(db.select(func.coalesce(func.sum(JournalLine.debit - JournalLine.credit), 0))
                                    .where(JournalLine.tenant_id == tenant_id,
                                           JournalLine.account_id == accounts[key],
                                           JournalLine.entry_date <= today)).scalar()
            return round(float(total or 0), 2)

        with _acting_as_tenant(tenant_id):
            flow = _cash_flow_for_day(today, settings)
            first_day = state.start_day + timedelta(days=1)
            _, last_day = _month_bounds(today.strftime('%Y-%m'))
            reports = _financial_report_months(first_day, last_day) if first_day <= last_day else {}

        def flow_end(key):
            value = flow.get(key)
            return None if value is None else round(float(value), 2)

        months = []
        month = state.start_day.strftime('%Y-%m')
        while month <= today.strftime('%Y-%m'):
            m_first, m_last = _month_bounds(month)
            if first_day <= m_last:
                frm = max(m_first, first_day)
                months.append({
                    'month': month,
                    'from': frm.isoformat(),
                    'partial': frm > m_first,
                    'books_cash_basis': round(_books_cash_basis_profit(tenant_id, month, frm), 2),
                    'reports': round(float((reports.get(month) or {}).get('profit') or 0), 2),
                })
            month = (m_last + timedelta(days=1)).strftime('%Y-%m')

        result = {
            'checked_at': _books_utc_stamp(datetime.utcnow()),
            'unbalanced_entries': unbalanced,
            'party_mismatches': mismatches,
            'cash': {'books': books_money('cash'), 'cash_flow': flow_end('cash_end')},
            'whish': {'books': books_money('whish'), 'cash_flow': flow_end('whish_end')},
            'unexplained_count': session.execute(db.select(func.count(JournalEntry.id)).where(
                JournalEntry.tenant_id == tenant_id, JournalEntry.kind == 'unexplained')).scalar() or 0,
            'problem_count': session.execute(db.select(func.count(LedgerProblem.id)).where(
                LedgerProblem.tenant_id == tenant_id)).scalar() or 0,
            'profit_by_month': months,
        }
    try:
        previous = json.loads(state.last_check) if state.last_check else {}
    except ValueError:
        previous = {}
    stored = dict(result)
    if isinstance(previous, dict) and 'cash_opening_unknown' in previous:
        stored['cash_opening_unknown'] = previous['cash_opening_unknown']
    state.last_check = json.dumps(stored)
    state.last_check_at = datetime.utcnow()
    session.flush()
    return result


def _books_day_arg(name):
    raw = request.args.get(name)
    if not raw:
        return None
    return datetime.strptime(raw, '%Y-%m-%d').date()  # ValueError -> 400 by the caller


@app.route('/api/books/accounts', methods=['GET'])
@jwt_required()
@admin_required()
def books_accounts():
    """Trial balance as of a day (default today): every account with its
    debit and credit totals over lines dated on or before it, and balance on
    its natural side (asset / expense: debit - credit; else credit - debit)."""
    tenant_id = current_tenant_id()
    try:
        as_of = _books_day_arg('as_of') or _tenant_today()
    except ValueError:
        return jsonify({'error': 'Use as_of as YYYY-MM-DD.'}), 400
    sums = {aid: (float(dr or 0), float(cr or 0)) for aid, dr, cr in db.session.execute(
        db.select(JournalLine.account_id, func.sum(JournalLine.debit), func.sum(JournalLine.credit))
        .where(JournalLine.tenant_id == tenant_id, JournalLine.entry_date <= as_of)
        .group_by(JournalLine.account_id)).all()}
    out, total_dr, total_cr = [], 0.0, 0.0
    for acc in LedgerAccount.query.filter_by(tenant_id=tenant_id).order_by(LedgerAccount.number, LedgerAccount.id):
        dr, cr = sums.get(acc.id, (0.0, 0.0))
        dr, cr = round(dr, 4), round(cr, 4)
        total_dr += dr
        total_cr += cr
        balance = dr - cr if acc.type in ('asset', 'expense') else cr - dr
        out.append({'key': acc.key, 'number': acc.number, 'name': acc.name, 'type': acc.type,
                    'debit': dr, 'credit': cr, 'balance': round(balance, 4)})
    return jsonify({'as_of': as_of.isoformat(), 'accounts': out,
                    'totals': {'debit': round(total_dr, 4), 'credit': round(total_cr, 4)}}), 200


@app.route('/api/books/journal', methods=['GET'])
@jwt_required()
@admin_required()
def books_journal():
    """Journal entries, newest first, each with all its lines. Filters:
    start_date / end_date (entry date, inclusive), account (key), party_type
    + party_id (entries with at least one matching line). Paged."""
    tenant_id = current_tenant_id()
    try:
        start = _books_day_arg('start_date')
        end = _books_day_arg('end_date')
        page = max(int(request.args.get('page') or 1), 1)
        per_page = min(max(int(request.args.get('per_page') or 50), 1), 200)
        party_id = request.args.get('party_id')
        party_id = int(party_id) if party_id not in (None, '') else None
    except ValueError:
        return jsonify({'error': 'Bad filter: dates are YYYY-MM-DD, page / per_page / party_id are numbers.'}), 400
    account = request.args.get('account')
    party_type = request.args.get('party_type')

    q = db.select(JournalEntry).where(JournalEntry.tenant_id == tenant_id)
    if start:
        q = q.where(JournalEntry.entry_date >= start)
    if end:
        q = q.where(JournalEntry.entry_date <= end)
    if account or party_type or party_id is not None:
        lines = db.select(JournalLine.entry_id).where(JournalLine.tenant_id == tenant_id)
        if account:
            account_id = db.session.execute(db.select(LedgerAccount.id).where(
                LedgerAccount.tenant_id == tenant_id, LedgerAccount.key == account)).scalar()
            if account_id is None:
                return jsonify({'items': [], 'total': 0}), 200
            lines = lines.where(JournalLine.account_id == account_id)
        if party_type:
            lines = lines.where(JournalLine.party_type == party_type)
        if party_id is not None:
            lines = lines.where(JournalLine.party_id == party_id)
        q = q.where(JournalEntry.id.in_(lines))
    total = db.session.execute(db.select(func.count()).select_from(q.subquery())).scalar() or 0
    entries = db.session.execute(q.order_by(JournalEntry.entry_date.desc(), JournalEntry.id.desc())
                                 .offset((page - 1) * per_page).limit(per_page)).scalars().all()

    ids = [e.id for e in entries]
    by_entry = {eid: [] for eid in ids}
    party_ids = {}
    if ids:
        for line, key in db.session.execute(
                db.select(JournalLine, LedgerAccount.key)
                .join(LedgerAccount, LedgerAccount.id == JournalLine.account_id)
                .where(JournalLine.tenant_id == tenant_id, JournalLine.entry_id.in_(ids))
                .order_by(JournalLine.id)).all():
            by_entry[line.entry_id].append((line, key))
            if line.party_type and line.party_id is not None:
                party_ids.setdefault(line.party_type, set()).add(line.party_id)
    # One query per party type for the whole page.
    models = {pt: model for model, pt in _LEDGER_PARTY_TYPES.items()}
    names = {}
    for pt, pids in party_ids.items():
        model = models.get(pt)
        if model is None:
            continue
        for pid, name in db.session.execute(db.select(model.id, model.name).where(
                model.tenant_id == tenant_id, model.id.in_(pids))).all():
            names[(pt, pid)] = name

    items = [{
        'id': e.id, 'date': e.entry_date.isoformat(), 'kind': e.kind, 'memo': e.memo,
        'created_by': e.created_by,
        'lines': [{'account': key, 'party_type': l.party_type, 'party_id': l.party_id,
                   'party_name': names.get((l.party_type, l.party_id)),
                   'debit': round(float(l.debit or 0), 4), 'credit': round(float(l.credit or 0), 4),
                   'source_type': l.source_type, 'source_id': l.source_id}
                  for l, key in by_entry[e.id]],
    } for e in entries]
    return jsonify({'items': items, 'total': total}), 200


@app.route('/api/books/check', methods=['GET'])
@jwt_required()
@admin_required()
def books_check():
    """When the books started and the last nightly check's result."""
    state = db.session.get(LedgerState, current_tenant_id())
    if state is None:
        return jsonify({'started_at': None, 'start_day': None, 'last_check': None}), 200
    full = _ledger_state_json(state)
    return jsonify({'started_at': full['started_at'], 'start_day': full['start_day'],
                    'last_check': full['last_check']}), 200


def ledger_nightly():
    """Nightly (after the other nightly jobs): start the books of every
    business that has not started them, else run its books check. Each
    tenant in its own try + commit, so one failing does not stop the rest."""
    with app.app_context():
        tenant_ids = [t for (t,) in db.session.execute(db.select(Tenant.id).order_by(Tenant.id)).all()]
        db.session.commit()  # each start_books begins its own transaction
        for tid in tenant_ids:
            try:
                if db.session.get(LedgerState, tid) is None:
                    # That read opened a transaction; start_books must begin
                    # its own (its snapshot), so end this one first.
                    db.session.rollback()
                    start_books(tid)
                else:
                    run_books_check(tid)
                db.session.commit()
            except Exception:
                db.session.rollback()
                logging.exception("books: nightly run failed for tenant %s", tid)


def resume_whatsapp_campaigns_with_context():
    with app.app_context():
        wa_campaigns.resume_stale(sys.modules[__name__])


_SCHEDULED_JOBS = {
    "generate_missing_payments": generate_missing_payments_with_context,
    "generate_missing_salary_charges": generate_missing_salary_charges_with_context,
    "recalculate_all_estimated_profits": recalculate_all_estimated_profits_with_context,
    "send_daily_whatsapp_keepalive": send_daily_whatsapp_keepalive_with_context,
    # Phase 3: opt-in only (BusinessSettings.upstream_sync_automation_enabled),
    # so this fires for every active tenant same as the jobs above but is a
    # genuine no-op for any tenant that hasn't turned it on. The per-customer
    # 20h freshness check in auto_sync_upstream_status_for_tenant is what
    # actually protects against over-syncing if this cron and a manual
    # trigger land close together, not anything about the schedule itself.
    "auto_sync_upstream_status": auto_sync_upstream_status_with_context,
    "check_pro_plan_expirations": check_pro_plan_expirations_with_context,
    "refresh_agent_mode_network_status": refresh_agent_mode_network_status_with_context,
    "whatsapp_connection_health": whatsapp_connection_health_with_context,
    # The books (roadmap 1C): starts unstarted businesses, else checks them.
    "ledger_nightly": ledger_nightly,
    # Restarts background WhatsApp campaigns whose sender died (deploy/restart).
    "resume_whatsapp_campaigns": resume_whatsapp_campaigns_with_context,
}


def _refresh_license_with_context():
    """Daily on-prem license refresh; a no-op outside on-prem mode."""
    with app.app_context():
        if onprem.is_onprem():
            onprem.refresh_license()


_SCHEDULED_JOBS["refresh_license"] = _refresh_license_with_context

# Timetable for the built-in scheduler (`flask run-scheduler`). Must match the
# cron lines in .github/workflows/scheduled-jobs.yml (a test enforces this).
SCHEDULE = {
    "generate_missing_payments": "0 2 * * *",
    "generate_missing_salary_charges": "10 2 * * *",
    "recalculate_all_estimated_profits": "20 2 * * *",
    "send_daily_whatsapp_keepalive": "30 2 * * *",
    "auto_sync_upstream_status": "40 2 * * *",
    "check_pro_plan_expirations": "50 2 * * *",
    "refresh_agent_mode_network_status": "*/15 * * * *",
    "whatsapp_connection_health": "5 * * * *",
    "ledger_nightly": "0 3 * * *",
    "resume_whatsapp_campaigns": "*/10 * * * *",
}
ONPREM_EXTRA_SCHEDULE = {"refresh_license": "0 3 * * *"}


def onprem_schedule():
    """SCHEDULE minus SaaS-only billing jobs, plus on-prem extras."""
    # Automatic WhatsApp connections need the SaaS platform Meta app, so
    # on-prem never has any to health-check.
    s = {k: v for k, v in SCHEDULE.items() if k not in ("check_pro_plan_expirations", "whatsapp_connection_health")}
    s.update(ONPREM_EXTRA_SCHEDULE)
    return s


@app.cli.command("run-scheduler")
def run_scheduler_command():
    """Run the built-in blocking scheduler (on-prem installs only)."""
    if not onprem.is_onprem():
        raise click.ClickException("run-scheduler is for DEPLOYMENT_MODE=onprem")
    tz = os.environ.get("TZ")
    sched = BlockingScheduler(timezone=tz) if tz else BlockingScheduler()
    for name, expr in onprem_schedule().items():
        sched.add_job(
            _run_scheduled_job, CronTrigger.from_crontab(expr, timezone=tz) if tz else CronTrigger.from_crontab(expr),
            args=[name, _SCHEDULED_JOBS[name]], id=name, name=name,
            max_instances=1, coalesce=True, misfire_grace_time=3600)
        logging.info(f"run-scheduler: registered {name} at '{expr}'")
    sched.add_job(
        _run_scheduled_job, "date",
        run_date=datetime.now(timezone.utc) + timedelta(seconds=60),
        args=["refresh_license", _SCHEDULED_JOBS["refresh_license"]],
        id="refresh_license_startup", name="refresh_license_startup")
    logging.info("run-scheduler: registered refresh_license startup run in 60s")
    sched.start()


@app.cli.command("run-scheduled-job")
@click.argument("job_name")
def run_scheduled_job_command(job_name):
    """Run one named job from _SCHEDULED_JOBS through _run_scheduled_job
    (Postgres advisory lock + ScheduledJobRun audit row), then exit. For
    local/manual use -- production is triggered over HTTP, see the route
    below."""
    fn = _SCHEDULED_JOBS.get(job_name)
    if fn is None:
        raise click.ClickException(
            f"Unknown scheduled job {job_name!r}. Valid names: {', '.join(sorted(_SCHEDULED_JOBS))}")
    _run_scheduled_job(job_name, fn)


# Bounded like AI_REPLY_GREENLET_POOL above, for the same reason: this fires
# the job in a background greenlet and returns immediately, rather than
# holding the request open for however long the job takes (generate_missing
# _payments, and especially auto_sync_upstream_status's Playwright scraping,
# can run well past gunicorn's --timeout 120 for a tenant with many
# customers). A small cap here is just defense-in-depth against something
# hammering this endpoint spawning unbounded concurrent job runs -- the
# advisory lock already makes a second trigger for the *same* job name a
# no-op, so this only matters for many *different* job names firing at once.
SCHEDULED_JOB_TRIGGER_POOL = _GeventPool(3) if gevent is not None else None
# Background senders for bulk actions' WhatsApp notifications (one greenlet
# per bulk request, sending its batch sequentially) -- bounded for the same
# reason as the pools above.
BULK_NOTIFY_GREENLET_POOL = _GeventPool(3) if gevent is not None else None


@app.route('/api/internal/scheduled-jobs/<job_name>', methods=['POST'])
def trigger_scheduled_job(job_name):
    """External trigger for one scheduled job, called by GitHub Actions'
    cron workflow (.github/workflows/scheduled-jobs.yml) -- see the big
    comment above _SCHEDULED_JOBS for why this replaced Render Cron Jobs.
    Gated by a shared secret (not a tenant/user JWT: nobody is logged in when
    a cron trigger fires), compared with hmac.compare_digest to avoid a
    timing side-channel. CRON_TRIGGER_SECRET unset means this deploy hasn't
    configured the trigger -- fail closed (503), not open.
    """
    secret = os.environ.get('CRON_TRIGGER_SECRET')
    if not secret:
        return jsonify({'error': 'Scheduled job trigger not configured'}), 503
    provided = request.headers.get('X-Cron-Secret', '')
    if not hmac.compare_digest(provided, secret):
        return jsonify({'error': 'Unauthorized'}), 401

    fn = _SCHEDULED_JOBS.get(job_name)
    if fn is None:
        return jsonify({'error': f"Unknown scheduled job {job_name!r}"}), 404

    if SCHEDULED_JOB_TRIGGER_POOL is not None:
        SCHEDULED_JOB_TRIGGER_POOL.spawn(_run_scheduled_job, job_name, fn)
    else:
        # No gevent (e.g. a sync-worker local run) -- nothing to spawn onto,
        # so run inline. Only reachable outside the gevent gunicorn worker
        # this app otherwise always runs under.
        _run_scheduled_job(job_name, fn)
    return jsonify({'status': 'accepted', 'job_name': job_name}), 202
 
    





# Shared by the customer create/update endpoints and the ONU-label /apply
# endpoint (see apply_onu_label_matches below) so the accepted MAC shape can
# never drift between the two call sites.
_MAC_HEX_RE = re.compile(r'^[0-9a-f]{12}$')
_MAC_SEPARATOR_RE = re.compile(r'[\s:.\-]')


def _canonical_mac(raw):
    """The colon-lowercase form of a MAC, or '' if it isn't one.

    Accepts every separator a MAC is realistically pasted with -- colons,
    hyphens (Windows' display format, and what the OLT's own web UI shows in
    places), dots, or none at all. Exactly one form is ever stored, so
    comparison stays a plain string match rather than a fuzzy one.

    A non-string (e.g. a bare int from a malformed request body) returns ''
    rather than reaching .strip() and raising AttributeError.
    """
    if not isinstance(raw, str):
        return ''
    digits = _MAC_SEPARATOR_RE.sub('', raw).lower()
    if not _MAC_HEX_RE.match(digits):
        return ''
    return ':'.join(digits[i:i + 2] for i in range(0, 12, 2))


def _validate_mac_address(raw, allow_empty):
    """Normalize and validate a MAC address string.

    Returns (mac_or_None, error_or_None) -- exactly one is ever set.

    `allow_empty` controls what a blank value means: on the customer
    endpoints an empty/null value clears the link, so allow_empty=True makes
    that normalize to (None, None); /apply requires a non-empty MAC for every
    link, so it passes allow_empty=False and gets an error instead.
    """
    if raw is None:
        raw = ''
    if not isinstance(raw, str):
        return None, f"'{raw}' is not a valid MAC address (expected form aa:bb:cc:dd:ee:ff)."
    if not raw.strip():
        if allow_empty:
            return None, None
        return None, 'Every link needs a mac_address'
    mac = _canonical_mac(raw)
    if not mac:
        return None, f"'{raw}' is not a valid MAC address (expected form aa:bb:cc:dd:ee:ff)."
    return mac, None


def _check_network_link_conflict(exclude_customer_id, network_device_id, pppoe_username,
                                  upstream_provider_id, upstream_username):
    """A given (server, username) pair identifies exactly one live network
    account/secret. Two ServiceBills customer rows quietly pointing at the
    same one is a real hazard -- e.g. a network account gets reused for a new
    customer after the old one churned, and if the old customer's record
    isn't unlinked first, a later action on either record (suspend, status
    check) can silently land on the other customer's actual connection.
    Returns an error message if `exclude_customer_id` isn't the sole holder
    of either pair, else None. `exclude_customer_id` may be None (new
    customer, nothing to exclude yet)."""
    if network_device_id and pppoe_username:
        q = tenant_query(Customer).filter_by(
            network_device_id=network_device_id, pppoe_username=pppoe_username)
        if exclude_customer_id:
            q = q.filter(Customer.id != exclude_customer_id)
        conflict = q.first()
        if conflict:
            return (f"Mikrotik username '{pppoe_username}' on this network device is already linked "
                     f"to customer '{conflict.name}' (id {conflict.id}). Unlink it there first.")
    if upstream_provider_id and upstream_username:
        q = tenant_query(Customer).filter_by(
            upstream_provider_id=upstream_provider_id, upstream_username=upstream_username)
        if exclude_customer_id:
            q = q.filter(Customer.id != exclude_customer_id)
        conflict = q.first()
        if conflict:
            return (f"Upstream username '{upstream_username}' on this provider is already linked "
                     f"to customer '{conflict.name}' (id {conflict.id}). Unlink it there first.")
    return None


def _customer_to_dict(c, upstream_names):
    return {
        'id': c.id,
        'name': c.name,
        'phone': c.phone,
        'address': c.address,
        'subscription_plan_id': c.subscription_plan_id,
        'subscription_start_date': c.subscription_start_date.strftime('%Y-%m-%d'),
        'subscription_expiry_date': c.subscription_expiry_date.strftime('%Y-%m-%d') if c.subscription_expiry_date else None,
        'is_subscription_active': c.is_subscription_active,
        'balance': float(c.balance) if c.balance else 0.0,
        'discount': float(c.discount) if c.discount else 0.0,
        'cost_override': float(c.cost_override) if c.cost_override is not None else None,
        'reseller_id': c.reseller_id,
        'upstream_provider_id': c.upstream_provider_id,
        'upstream_provider_name': upstream_names.get(c.upstream_provider_id),
        'upstream_username': c.upstream_username,
        'upstream_actual_expiry': c.upstream_actual_expiry.strftime('%Y-%m-%d') if c.upstream_actual_expiry else None,
        'upstream_last_status': c.upstream_last_status,
        'upstream_last_synced_at': c.upstream_last_synced_at.strftime('%Y-%m-%d %H:%M:%S') if c.upstream_last_synced_at else None,
        'upstream_drift': _compute_upstream_drift(c),
        'network_device_id': c.network_device_id,
        'pppoe_username': c.pppoe_username,
        'onu_mac_address': c.onu_mac_address,
        'cpe_mac_address': c.cpe_mac_address,
        'notes': c.notes,
        'subscription_plan': c.subscription_plan.to_dict() if c.subscription_plan else None,
        # Values for the "send by hand" WhatsApp texts (wa_messages.py).
        'message_fields': wa_messages.customer_values(c),
    }


@app.route('/api/customers', methods=['GET'])
@jwt_required()
def get_customers():
    try:
        page = int(request.args.get('page', 1))
        per_page = int(request.args.get('per_page', 25))
        search_query = request.args.get('search', '').strip()

        reseller_id = request.args.get('reseller_id')
        sort_by = request.args.get('sort_by', 'expiry_date') # name, address, expiry_date
        sort_desc = request.args.get('sort_desc', 'true').lower() == 'true'
        # 'active' / 'canceled' / 'all' (default, for callers that predate it).
        # Filtered here rather than in the browser so pagination counts and
        # page sizes reflect what's actually shown.
        status = request.args.get('status', 'all').lower()

        # Build the query with join to subscription plan
        query = tenant_query(Customer).options(db.joinedload(Customer.subscription_plan))

        if reseller_id:
            query = query.filter(Customer.reseller_id == reseller_id)
        if status == 'active':
            query = query.filter(Customer.is_subscription_active.is_(True))
        elif status == 'canceled':
            query = query.filter(Customer.is_subscription_active.isnot(True))
        # Day of the month the subscription ends on (1-31) -- the same stored
        # day renewals keep (see _renew_subscription_core), e.g. everyone due
        # on the 1st. Anything else (absent, blank, out of range) = no filter.
        expiry_day = request.args.get('expiry_day', type=int)
        if expiry_day and 1 <= expiry_day <= 31:
            query = query.filter(db.extract('day', Customer.subscription_expiry_date) == expiry_day)

        if search_query:
            # OPTIMIZED: Use prefix matching for better index usage
            # Allows database to use indexes on name, phone, address columns
            query = query.filter(
                db.or_(
                    Customer.name.ilike(f'{search_query}%'),      # Changed from %{search_query}%
                    Customer.phone.ilike(f'{search_query}%'),     # Changed from %{search_query}%
                    Customer.address.ilike(f'{search_query}%')    # Changed from %{search_query}%
                )
            )

        # Sorting logic
        if sort_by == 'name':
            order_col = Customer.name
        elif sort_by == 'address':
            order_col = Customer.address
        else:
            order_col = Customer.subscription_expiry_date
        
        # Customer.id breaks ties (many customers share an expiry date) so a
        # row can't appear on two pages or on neither.
        if sort_desc:
            query = query.order_by(order_col.desc(), Customer.id.desc())
        else:
            query = query.order_by(order_col.asc(), Customer.id.asc())

        pagination = query.paginate(page=page, per_page=per_page, error_out=False)
        
        # Resolve this page's upstream names in one query rather than lazy-
        # loading the Customer.upstream_provider backref once per card.
        upstream_ids = {c.upstream_provider_id for c in pagination.items if c.upstream_provider_id}
        upstream_names = {p.id: p.name for p in tenant_query(UpstreamProvider).filter(
            UpstreamProvider.id.in_(upstream_ids)).all()} if upstream_ids else {}

        customers_with_plans = [_customer_to_dict(c, upstream_names) for c in pagination.items]
        
        return jsonify({
            'customers': customers_with_plans,
            'total': pagination.total,
            'pages': pagination.pages,
            'current_page': page
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 400
    

@app.route('/api/customers/options', methods=['GET'])
@jwt_required()
def get_customer_options():
    rows = (tenant_query(Customer)
            .with_entities(Customer.id, Customer.name, Customer.phone)
            .order_by(Customer.name, Customer.id)
            .all())
    return jsonify([{'id': row.id, 'name': row.name, 'phone': row.phone} for row in rows])


@app.route('/api/customers/<int:customer_id>', methods=['GET'])
@jwt_required()
def get_customer_detail(customer_id):
    c = tenant_query(Customer).filter(Customer.id == customer_id).first()
    if c is None:
        return jsonify({'error': 'Customer not found'}), 404

    upstream_names = {}
    if c.upstream_provider_id:
        provider = tenant_query(UpstreamProvider).filter(
            UpstreamProvider.id == c.upstream_provider_id).first()
        if provider is not None:
            upstream_names[provider.id] = provider.name

    return jsonify(_customer_to_dict(c, upstream_names))


from datetime import datetime, timezone

def _check_cpe_mac_available(mac, customer_id=None):
    """Return an error message if another customer in this tenant already
    holds this CPE MAC, else None.

    The DB constraint uq_customer_tenant_cpe_mac is the real guarantee; this
    exists to name the other customer, because "duplicate MAC" alone leaves
    the operator hunting through 300 records for the clash.
    """
    if not mac:
        return None
    query = tenant_query(Customer).filter(Customer.cpe_mac_address == mac)
    if customer_id is not None:
        query = query.filter(Customer.id != customer_id)
    holder = query.first()
    if holder:
        return (f"CPE MAC {mac} is already recorded for "
                f"{holder.name}. A router belongs to one customer.")
    return None


def _cpe_mac_integrity_error(exc, mac):
    """True if an IntegrityError is the uq_customer_tenant_cpe_mac backstop
    firing -- i.e. a concurrent request won the race between
    _check_cpe_mac_available's read and this request's write.

    Matches against exc.orig (the driver-level error), never str(exc):
    SQLAlchemy's own __str__ embeds the failing statement, and the customer
    INSERT/UPDATE lists cpe_mac_address among its columns on every write, so
    matching the full wrapped exception would misattribute an unrelated
    violation (e.g. a stale reseller_id's foreign key) as a CPE MAC
    duplicate. exc.orig carries only the driver's own message, which names
    'uq_customer_tenant_cpe_mac' on Postgres and the column
    'cpe_mac_address' on SQLite, so 'cpe_mac' matches both without depending
    on driver-specific structured error fields. Guarded on `mac` being
    truthy because NULLs never collide on this constraint, so a falsy mac
    means whatever fired is unrelated to CPE MAC.
    """
    return bool(mac) and 'cpe_mac' in str(getattr(exc, 'orig', exc)).lower()


def _cpe_mac_conflict_message(mac, customer_id=None):
    """Friendly message for a raced CPE MAC collision caught by the DB
    constraint after the pre-check already passed. Re-runs the same check
    used before the write: the racing request has since committed, so it now
    finds the real holder and names them exactly as the pre-check would have.
    Falls back to a generic message in the unlikely event the holder can't be
    found any more (e.g. deleted again between the failed commit and here).
    """
    return _check_cpe_mac_available(mac, customer_id) or (
        f"CPE MAC {mac} is already recorded for another customer. "
        f"A router belongs to one customer.")


@app.route('/api/customers', methods=['POST'])
@jwt_required()
@subscription_desk_required()
def add_customer():
    pending_notifications = []
    try:
        # Plan-gating: enforce the tenant's customer limit (None = unlimited).
        _limit = plans.limits(current_tenant().plan)["max_customers"]
        if _limit is not None and tenant_query(Customer).count() >= _limit:
            return jsonify({"message": f"Customer limit ({_limit}) reached for your plan. "
                                       f"Upgrade to add more."}), 402
        data = request.json
        subscription_start_date = (
            datetime.strptime(data.get('subscription_start_date'), '%Y-%m-%d')
            if data.get('subscription_start_date')
            # Naive UTC to stay consistent with datetime.utcnow() used in the
            # back-dated payment loop below (and elsewhere in the app). Using an
            # aware datetime here crashes the loop's naive/aware comparison.
            else datetime.utcnow()
        )
        subscription_plan = tenant_query(SubscriptionPlan).filter_by(id=data['subscription_plan_id']).first()
        if not subscription_plan:
            return jsonify({'message': 'Subscription plan not found!'}), 404

        try:
            discount = float(data.get('discount', 0.0))
        except (TypeError, ValueError):
            return jsonify({'error': 'discount must be a valid number.'}), 400
        if not math.isfinite(discount) or discount < 0:
            return jsonify({'error': 'discount cannot be negative.'}), 400
        raw_cost_override = data.get('cost_override')
        if raw_cost_override not in (None, ''):
            try:
                cost_override = float(raw_cost_override)
            except (TypeError, ValueError):
                return jsonify({'error': 'cost_override must be a valid number.'}), 400
            if not math.isfinite(cost_override) or cost_override < 0:
                return jsonify({'error': 'cost_override cannot be negative.'}), 400
        else:
            cost_override = None

        conflict_error = _check_network_link_conflict(
            None,
            data.get('network_device_id') or None, data.get('pppoe_username') or None,
            data.get('upstream_provider_id') or None, data.get('upstream_username') or None,
        )
        if conflict_error:
            return jsonify({'error': conflict_error}), 400

        # onu_mac_address is manually editable from the start (see
        # docs/superpowers/specs/2026-09-01-network-topology-tree-design.md) --
        # not just written once by the label-matcher /apply endpoint -- so it
        # needs the same shape validation as that endpoint applies. An empty
        # value is fine here (no link yet), normalized to None.
        onu_mac_address, mac_error = _validate_mac_address(
            data.get('onu_mac_address'), allow_empty=True)
        if mac_error:
            return jsonify({'error': mac_error}), 400

        # cpe_mac_address is the customer's own router, as the OLT learns it --
        # unique per customer (unlike onu_mac_address, which many customers can
        # share). The duplicate check gives a friendly, name-the-holder error;
        # uq_customer_tenant_cpe_mac is the real guarantee underneath.
        cpe_mac_address, cpe_error = _validate_mac_address(
            data.get('cpe_mac_address'), allow_empty=True)
        if cpe_error:
            return jsonify({'error': cpe_error}), 400
        duplicate = _check_cpe_mac_available(cpe_mac_address)
        if duplicate:
            return jsonify({'error': duplicate}), 400

        # Create new customer first
        new_customer = new_for_tenant(
            Customer,
            name=data['name'],
            phone=data['phone'],
            address=data['address'],
            sector=data.get('sector'),
            subscription_plan_id=data['subscription_plan_id'],
            discount=discount,
            cost_override=cost_override,
            subscription_start_date=subscription_start_date,
            # Expiry date will be set by the payment loop
            subscription_expiry_date=subscription_start_date,
            is_subscription_active=True,
            balance=0.0,
            reseller_id=data.get('reseller_id') if data.get('reseller_id') != "" else None,
            upstream_provider_id=data.get('upstream_provider_id') or None,
            upstream_username=data.get('upstream_username') or None,
            network_device_id=data.get('network_device_id') or None,
            pppoe_username=data.get('pppoe_username') or None,
            onu_mac_address=onu_mac_address,
            cpe_mac_address=cpe_mac_address,
            notes=_clean_customer_notes(data.get('notes'))
        )
        db.session.add(new_customer)
        db.session.flush() # Flush to get new_customer.id

        # --- FIX: Generate all back-dated payments upon creation ---
        # OPTIMIZED: Limit to last 3 months to prevent long blocking operations
        max_backdate = datetime.utcnow() - timedelta(days=90)
        next_billing_date = max(subscription_start_date, max_backdate)
        total_due = 0

        while next_billing_date <= datetime.utcnow():
            amount_due = subscription_plan.price - (new_customer.discount or 0.0)
            if amount_due < 0:
                amount_due = 0.0

            if amount_due > 0:
                if new_customer.reseller_id:
                    reseller = tenant_query(Reseller).filter_by(id=new_customer.reseller_id).first()
                    if reseller:
                        reseller.balance += amount_due
                        reseller_payment = new_for_tenant(
                            ResellerPayment,
                            reseller_id=reseller.id,
                            customer_id=new_customer.id,
                            amount=amount_due,
                            type='credit_added',
                            date=next_billing_date,
                            description=f'Initial charge for customer {new_customer.name}'
                        )
                        db.session.add(reseller_payment)
                else:
                    new_payment = new_for_tenant(
                        Payment,
                        customer_id=new_customer.id,
                        amount=amount_due,
                        paid=False,
                        date=next_billing_date,
                        pre_payment=False
                    )
                    db.session.add(new_payment)
                    _maybe_create_customer_payment_link(new_payment, new_customer, notify_later=pending_notifications)
                    total_due += amount_due

            # Move to the next billing cycle
            if subscription_plan.billing_cycle == 'monthly':
                next_billing_date += relativedelta(months=1)
            elif subscription_plan.billing_cycle == 'yearly':
                next_billing_date += relativedelta(years=1)
        
        # Update customer's balance and expiry date
        new_customer.balance -= total_due
        new_customer.subscription_expiry_date = next_billing_date

        # Handle any immediate additional payment
        addon_amount = float(data.get('additional_payment_amount', 0))
        if addon_amount > 0:
            addon_payment = new_for_tenant(
                Payment,
                customer_id=new_customer.id,
                amount=addon_amount,
                paid=False,
                date=datetime.utcnow(),
                pre_payment=False,
            )
            db.session.add(addon_payment)
            _maybe_create_customer_payment_link(addon_payment, new_customer, notify_later=pending_notifications)
            new_customer.balance -= addon_amount
        # --- ADDED: Reconcile balance after creating customer and all initial charges ---
        apply_customer_balance_to_unpaid_payments(new_customer, notify_later=pending_notifications)

        db.session.commit()
        recalculate_estimated_profit(new_customer.tenant_id)

        pending_notifications.append(_customer_whatsapp_sender(new_customer, 'subscription_created', {
            'plan_name': subscription_plan.name,
            'expiry_date': new_customer.subscription_expiry_date.strftime('%Y-%m-%d'),
            'balance': new_customer.balance,
        }))
        _dispatch_customer_notifications(pending_notifications)

        return jsonify({
            'message': 'Customer added successfully!',
            'customer_id': new_customer.id,
            'balance': float(new_customer.balance),
            'subscription_expiry': new_customer.subscription_expiry_date.strftime('%Y-%m-%d')
        }), 201

    except IntegrityError as e:
        db.session.rollback()
        if _cpe_mac_integrity_error(e, cpe_mac_address):
            return jsonify({'error': _cpe_mac_conflict_message(cpe_mac_address)}), 409
        traceback.print_exc()
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 400



@app.route('/api/customers/<int:customer_id>', methods=['PUT'])
@jwt_required()
@subscription_desk_required()
def update_customer(customer_id):
    try:
        customer = tenant_query(Customer).filter_by(id=customer_id).first()
        if not customer:
            return jsonify({'message': 'Customer not found!'}), 404

        estimate_fields = ('subscription_plan_id', 'discount', 'cost_override', 'is_subscription_active')
        previous_estimate_values = tuple(getattr(customer, field) for field in estimate_fields)
        data = request.json
        if _is_cashier_only() and 'balance' in (data or {}):
            return jsonify({'error': 'Your role cannot change the account balance.'}), 403
        # Bound up front (not just inside the 'cpe_mac_address' branch below)
        # so the IntegrityError handler can reference it without an
        # UnboundLocalError when the request never touched this field.
        cpe_mac_address = None

        # Update basic customer information
        if 'name' in data:
            customer.name = data['name']
        if 'phone' in data:
            customer.phone = data['phone']
        if 'address' in data:
            customer.address = data['address']
        if 'sector' in data:
            customer.sector = data['sector']
        if 'discount' in data:
            try:
                new_discount = float(data['discount'])
            except (TypeError, ValueError):
                return jsonify({'error': 'discount must be a valid number.'}), 400
            if not math.isfinite(new_discount) or new_discount < 0:
                return jsonify({'error': 'discount cannot be negative.'}), 400
            customer.discount = new_discount
        if 'cost_override' in data:
            if data['cost_override'] not in (None, ''):
                try:
                    new_cost_override = float(data['cost_override'])
                except (TypeError, ValueError):
                    return jsonify({'error': 'cost_override must be a valid number.'}), 400
                if not math.isfinite(new_cost_override) or new_cost_override < 0:
                    return jsonify({'error': 'cost_override cannot be negative.'}), 400
                customer.cost_override = new_cost_override
            else:
                customer.cost_override = None
        if 'balance' in data:
            _adjust_balance(customer, 'customer', data['balance'], data)
        if 'reseller_id' in data:
            new_reseller_id = data['reseller_id'] if data['reseller_id'] != "" else None
            old_reseller_id = customer.reseller_id
            
            if old_reseller_id != new_reseller_id:
                # Leaving a reseller moves no money: the charges already billed
                # to that reseller were for months the customer was theirs, so
                # they stay there; only future cycles go to the new owner (the
                # scheduler resumes from subscription_expiry_date, see
                # generate_missing_payments). The old code reversed the
                # customer's whole billing history off the reseller, including
                # months the reseller had already paid for.
                if not old_reseller_id and new_reseller_id:
                    # Joining a reseller from independent: the reseller takes
                    # over the customer's unpaid bills. They are cancelled on
                    # the customer (not marked paid -- no money came in, so it
                    # is not revenue until the reseller pays) and the same
                    # total is charged to the reseller. Bills a collector
                    # already holds cash for stay with the customer until that
                    # collection is confirmed; any credit stays the customer's.
                    new_reseller = tenant_query(Reseller).filter_by(id=new_reseller_id).first()
                    bills = _open_bills(customer, uncollected_only=True) if new_reseller else []
                    taken_over = round(sum(float(b.amount) for b in bills), 4)
                    for bill in bills:
                        customer.balance += float(bill.amount)
                        _detach_payment_dependents(bill)
                        db.session.delete(bill)
                    if taken_over > 0:
                        new_reseller.balance += taken_over
                        count = f"{len(bills)} unpaid bill{'s' if len(bills) != 1 else ''}"
                        db.session.add(ResellerPayment(
                            reseller_id=new_reseller.id, customer_id=customer.id, amount=taken_over,
                            type='credit_added',
                            description=f"Took over {count} of customer {customer.name}"
                        ))

            customer.reseller_id = new_reseller_id

        # Upstream provider / Mikrotik links are pure tracking metadata (unlike
        # reseller_id above, no money moves when they change) -- plain assignment,
        # but first check the *effective* new state (existing value unless this
        # request overrides it) doesn't collide with some other customer already
        # holding the same network account.
        effective_network_device_id = (data['network_device_id'] if 'network_device_id' in data
                                        else customer.network_device_id) or None
        effective_pppoe_username = (data['pppoe_username'] if 'pppoe_username' in data
                                     else customer.pppoe_username) or None
        effective_upstream_provider_id = (data['upstream_provider_id'] if 'upstream_provider_id' in data
                                           else customer.upstream_provider_id) or None
        effective_upstream_username = (data['upstream_username'] if 'upstream_username' in data
                                        else customer.upstream_username) or None
        conflict_error = _check_network_link_conflict(
            customer.id,
            effective_network_device_id, effective_pppoe_username,
            effective_upstream_provider_id, effective_upstream_username,
        )
        if conflict_error:
            return jsonify({'error': conflict_error}), 400

        if 'upstream_provider_id' in data:
            customer.upstream_provider_id = effective_upstream_provider_id
        if 'upstream_username' in data:
            customer.upstream_username = effective_upstream_username
        if 'network_device_id' in data:
            customer.network_device_id = effective_network_device_id
        if 'pppoe_username' in data:
            customer.pppoe_username = effective_pppoe_username

        # onu_mac_address: same "manually editable afterwards" contract as
        # pppoe_username above -- the label-matcher /apply endpoint is a
        # convenience for the initial backfill, not the only way to write
        # this field, so staff must be able to fix or clear a bad link here.
        # No conflict check (unlike mikrotik/upstream above): many customers
        # can legitimately share one ONU (see the Customer.onu_mac_address
        # column comment), so there is nothing to collide on.
        if 'onu_mac_address' in data:
            onu_mac_address, mac_error = _validate_mac_address(
                data['onu_mac_address'], allow_empty=True)
            if mac_error:
                return jsonify({'error': mac_error}), 400
            customer.onu_mac_address = onu_mac_address

        # cpe_mac_address: only touched when the key is present -- absent
        # means "leave alone", empty string means "clear". Unlike
        # onu_mac_address above, this field is unique per tenant (a router
        # belongs to one customer), so re-check on every update, excluding
        # this customer's own row -- otherwise re-saving their existing MAC
        # would reject itself.
        if 'cpe_mac_address' in data:
            cpe_mac_address, cpe_error = _validate_mac_address(
                data['cpe_mac_address'], allow_empty=True)
            if cpe_error:
                return jsonify({'error': cpe_error}), 400
            duplicate = _check_cpe_mac_available(cpe_mac_address, customer.id)
            if duplicate:
                return jsonify({'error': duplicate}), 400
            customer.cpe_mac_address = cpe_mac_address

        # Handle subscription plan change
        if 'subscription_plan_id' in data and data['subscription_plan_id'] != customer.subscription_plan_id:
            new_plan = tenant_query(SubscriptionPlan).filter_by(id=data['subscription_plan_id']).first()
            if not new_plan:
                return jsonify({'message': 'Subscription plan not found!'}), 404

            # Multi-currency (see docs/superpowers/specs/2026-08-27-multi-currency-accounting-design.md):
            # a customer's balance is denominated in their current plan's
            # currency. Changing to a plan in a different currency while a
            # non-zero balance exists would silently re-value that balance --
            # block it and require settling to zero first, rather than
            # guessing at a conversion.
            old_plan = tenant_query(SubscriptionPlan).filter_by(id=customer.subscription_plan_id).first()
            if old_plan and new_plan.currency != old_plan.currency and float(customer.balance or 0) != 0.0:
                return jsonify({'error': (
                    f"Cannot change this customer's plan from {old_plan.currency} to {new_plan.currency} "
                    f"while they have a non-zero balance ({float(customer.balance):.2f} {old_plan.currency}). "
                    f"Settle their balance to zero first, then change the plan.")}), 400

            old_plan_id = customer.subscription_plan_id
            customer.subscription_plan_id = data['subscription_plan_id']
            
            # Log plan change (optional)
            print(f"Customer {customer.id} plan changed from {old_plan_id} to {data['subscription_plan_id']}")
        
        # Handle subscription start date change (if provided)
        if 'subscription_start_date' in data:
            try:
                new_start_date = datetime.strptime(data['subscription_start_date'], '%Y-%m-%d')
                customer.subscription_start_date = new_start_date
            except ValueError:
                return jsonify({'message': 'Invalid subscription start date format. Use YYYY-MM-DD.'}), 400
        
        # Handle subscription status change
        if 'is_subscription_active' in data:
            customer.is_subscription_active = bool(data['is_subscription_active'])
            
        if 'whatsapp_notifications_enabled' in data:
            customer.whatsapp_notifications_enabled = bool(data['whatsapp_notifications_enabled'])

        if 'notes' in data:
            customer.notes = _clean_customer_notes(data['notes'])
        
        db.session.commit()
        if any(getattr(customer, field) != previous
               for field, previous in zip(estimate_fields, previous_estimate_values)):
            recalculate_estimated_profit(customer.tenant_id)

        return jsonify({
            'message': 'Customer updated successfully!',
            'customer': {
                'id': customer.id,
                'name': customer.name,
                'phone': customer.phone,
                'address': customer.address,
                'subscription_plan_id': customer.subscription_plan_id,
                'discount': float(customer.discount),
                'cost_override': float(customer.cost_override) if customer.cost_override is not None else None,
                'subscription_start_date': customer.subscription_start_date.strftime('%Y-%m-%d'),
                'subscription_expiry_date': customer.subscription_expiry_date.strftime('%Y-%m-%d') if customer.subscription_expiry_date else None,
                'is_subscription_active': customer.is_subscription_active,
                'balance': float(customer.balance),
                'reseller_id': customer.reseller_id,
                'upstream_provider_id': customer.upstream_provider_id,
                'upstream_username': customer.upstream_username,
                'network_device_id': customer.network_device_id,
                'pppoe_username': customer.pppoe_username,
                'onu_mac_address': customer.onu_mac_address,
                'cpe_mac_address': customer.cpe_mac_address,
                'notes': customer.notes
            }
        }), 200

    except IntegrityError as e:
        db.session.rollback()
        if _cpe_mac_integrity_error(e, cpe_mac_address):
            return jsonify({'error': _cpe_mac_conflict_message(cpe_mac_address, customer_id)}), 409
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500
    except BalanceReasonRequired:
        raise  # -> 400 from the app-wide handler
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500



CUSTOMER_NOTES_MAX_LEN = 2000


def _clean_customer_notes(raw):
    """Normalize a customer's notes field: blank -> None, trimmed, capped."""
    text = (raw or '').strip() if isinstance(raw, str) else ('' if raw is None else str(raw).strip())
    return text[:CUSTOMER_NOTES_MAX_LEN] or None


def _delete_customer_core(customer):
    """Delete one customer (cascade handles related records). Caller commits
    and triggers recalculate_estimated_profit."""
    # The inbox conversation outlives the customer: unlink it explicitly (the
    # FK's ondelete='SET NULL' covers Postgres; this also covers SQLite, which
    # doesn't enforce FKs by default, and keeps the ORM from ever issuing a
    # DELETE that the constraint would reject).
    WhatsAppConversation.query.filter_by(customer_id=customer.id).update(
        {'customer_id': None}, synchronize_session=False)
    # Books: the customer's bills and receipts stay posted (money really
    # received must not leave the books); their leftover balance is written
    # off to Balance corrections, and the cascade below is not reversed.
    _ledger_write_off_customer(customer)
    db.session.info.setdefault('ledger_deleting_customers', set()).add(customer.id)
    db.session.delete(customer)


@app.route('/api/customers/<int:customer_id>', methods=['DELETE'])
@jwt_required()
@admin_or_finance_required()
def delete_customer(customer_id):
    try:
        customer = tenant_query(Customer).filter_by(id=customer_id).first()
        if not customer:
            return jsonify({'message': 'Customer not found!'}), 404

        if _locked_through() is not None:
            locked_day = _locked_payment_day(Payment.query.filter_by(
                tenant_id=customer.tenant_id, customer_id=customer.id, paid=True).all())
            if locked_day is not None:
                return _assert_day_open(locked_day)

        tenant_id = customer.tenant_id
        _delete_customer_core(customer)
        db.session.commit()
        recalculate_estimated_profit(tenant_id)

        return jsonify({'message': 'Customer and all related data deleted successfully!'}), 200
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/customers/bulk_delete', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
def bulk_delete_customers():
    """Delete a batch of customers in a single request instead of one HTTP
    round trip per row. Recomputes estimated profit once for the whole batch
    rather than once per customer."""
    customer_ids = request.json.get('customer_ids', []) if request.json else []
    if not customer_ids:
        return jsonify({'message': 'customer_ids is required.'}), 400

    customers = tenant_query(Customer).filter(Customer.id.in_(customer_ids)).all()
    found_ids = {c.id for c in customers}

    if found_ids and _locked_through() is not None:
        locked_day = _locked_payment_day(tenant_query(Payment).filter(
            Payment.customer_id.in_(found_ids), Payment.paid == True).all())
        if locked_day is not None:
            return _assert_day_open(locked_day)

    succeeded = []
    failed = [{'id': cid, 'error': 'Customer not found'} for cid in customer_ids if cid not in found_ids]
    tenant_id = current_tenant_id()

    for customer in customers:
        try:
            _delete_customer_core(customer)
            db.session.commit()
            succeeded.append(customer.id)
        except Exception as e:
            db.session.rollback()
            failed.append({'id': customer.id, 'error': str(e)})

    if succeeded:
        recalculate_estimated_profit(tenant_id)

    return jsonify({'succeeded': succeeded, 'failed': failed}), 200








@app.route('/api/payments/generate_future', methods=['POST'])
@jwt_required()
@subscription_desk_required()
def generate_future_payments():
    pending_notifications = []
    try:
        data = request.json
        customer_id = data.get('customer_id')
        until_date_str = data.get('until_date')
        
        if not until_date_str:
            return jsonify({'error': '"until_date" is required.'}), 400
        
        until_date = datetime.strptime(until_date_str, '%Y-%m-%d').date()
        today = datetime.utcnow().date()
        
        query = tenant_query(Customer).filter_by(is_subscription_active=True)
        if customer_id and customer_id != 'all':
            query = query.filter_by(id=customer_id)
            
        customers_to_process = query.all()
        payments_created_count = 0

        for customer in customers_to_process:
            if customer.reseller_id:
                continue # Do not auto-generate pending payments for reseller customers
            
            subscription_plan = tenant_query(SubscriptionPlan).filter_by(id=customer.subscription_plan_id).first()
            if not subscription_plan:
                continue

            # Get billing day from subscription start
            subscription_start = customer.subscription_start_date
            if hasattr(subscription_start, 'date'):
                subscription_start = subscription_start.date()
            
            billing_day = subscription_start.day
            
            # Find all existing payments for this customer
            existing_payments = tenant_query(Payment).filter_by(customer_id=customer.id).all()
            existing_payment_dates = set()
            for p in existing_payments:
                if hasattr(p.date, 'date'):
                    existing_payment_dates.add(p.date.date())
                else:
                    existing_payment_dates.add(p.date)
            
            # Check if customer already has a payment in current billing cycle
            current_cycle_start = None
            
            # Find current billing cycle start based on subscription billing day
            current_month_billing = today.replace(day=min(billing_day, 28))
            try:
                if billing_day <= 28:
                    current_month_billing = today.replace(day=billing_day)
                else:
                    import calendar
                    last_day = calendar.monthrange(today.year, today.month)[1]
                    current_month_billing = today.replace(day=min(billing_day, last_day))
            except ValueError:
                current_month_billing = today.replace(day=28)
            
            # Determine if we're in the current billing cycle or past it
            if today >= current_month_billing:
                current_cycle_start = current_month_billing
            else:
                # We're before this month's billing date, so current cycle started last month
                if today.month == 1:
                    prev_month = today.replace(year=today.year-1, month=12)
                else:
                    prev_month = today.replace(month=today.month-1)
                
                try:
                    if billing_day <= 28:
                        current_cycle_start = prev_month.replace(day=billing_day)
                    else:
                        import calendar
                        last_day = calendar.monthrange(prev_month.year, prev_month.month)[1]
                        current_cycle_start = prev_month.replace(day=min(billing_day, last_day))
                except ValueError:
                    current_cycle_start = prev_month.replace(day=28)
            
            # Check if customer has payment in current cycle (from current_cycle_start to today)
            has_payment_in_current_cycle = False
            for payment_date in existing_payment_dates:
                if current_cycle_start <= payment_date <= today:
                    has_payment_in_current_cycle = True
                    print(f"Customer {customer.id} already has payment on {payment_date} in current cycle (started {current_cycle_start})")
                    break
            check_date = current_cycle_start

            # If customer already has payment in current cycle, skip creating next cycle payment
            if has_payment_in_current_cycle:
                print(f"Skipping customer {customer.id} - already has payment in current billing cycle")
                continue
            
            # Generate next billing date(s) within the until_date range
            next_billing_date = current_cycle_start
            
            # Move to next billing cycle if we already have payment for current cycle start
            if next_billing_date in existing_payment_dates or next_billing_date < today:
                if subscription_plan.billing_cycle == 'monthly':
                    try:
                        if next_billing_date.month == 12:
                            next_billing_date = next_billing_date.replace(year=next_billing_date.year + 1, month=1)
                        else:
                            next_billing_date = next_billing_date.replace(month=next_billing_date.month + 1)
                    except ValueError:
                        import calendar
                        next_year = next_billing_date.year + (1 if next_billing_date.month == 12 else 0)
                        next_month = 1 if next_billing_date.month == 12 else next_billing_date.month + 1
                        last_day = calendar.monthrange(next_year, next_month)[1]
                        next_billing_date = next_billing_date.replace(
                            year=next_year, 
                            month=next_month, 
                            day=min(billing_day, last_day)
                        )
                elif subscription_plan.billing_cycle == 'yearly':
                    try:
                        next_billing_date = next_billing_date.replace(year=next_billing_date.year + 1)
                    except ValueError:
                        next_billing_date = next_billing_date.replace(year=next_billing_date.year + 1, day=28)
            
            # Only create a pending payment if:
            # 1. The billing date is inside the generation window
            # 2. There is NO unpaid payment already created for the same billing date
            if next_billing_date <= until_date:
                amount_due = max(subscription_plan.price - (customer.discount or 0.0), 0.0)
                # customer.reseller_id customers already `continue`d out of this loop
                # above -- reseller billing is handled exclusively by the daily
                # scheduler (generate_missing_payments), never by this manual button.
                if amount_due > 0 and not has_pending_payment(customer.id, next_billing_date, customer.tenant_id):
                    new_payment = Payment(
                        customer_id=customer.id,
                        amount=amount_due,
                        paid=False,
                        date=check_date,
                        pre_payment=False
                    )
                    db.session.add(new_payment)
                    _maybe_create_customer_payment_link(new_payment, customer, notify_later=pending_notifications)
                    customer.balance -= amount_due
                    payments_created_count += 1

                    print(
                        f"Generated billing item for customer {customer.id} "
                        f"({customer.name}) on {next_billing_date} "
                        f"(amount: ${amount_due})"
                    )

            # Reconcile only AFTER possible creation
            apply_customer_balance_to_unpaid_payments(customer, notify_later=pending_notifications)

        db.session.commit()
        _dispatch_customer_notifications(pending_notifications)
        return jsonify({'message': f'{payments_created_count} future payment(s) generated successfully.'}), 200

    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500



        
@app.route('/api/subscription_plans', methods=['GET'])
@jwt_required()
@subscription_desk_required()
def get_subscription_plans():
    subscription_plans = tenant_query(SubscriptionPlan).all()
    return jsonify([plan.to_dict() for plan in subscription_plans]) # Use to_dict() for consistency

@app.route('/api/subscription_plans', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
def add_subscription_plan():
    try:
        data = request.json

        # Explicitly check for required fields and their types
        required_fields = ['name', 'price', 'billing_cycle']
        for field in required_fields:
            if field not in data or not data[field]:
                return jsonify({'error': f"Missing or empty required field: {field}"}), 400

        try:
            price = float(data['price'])
        except ValueError:
            return jsonify({'error': "Price must be a valid number."}), 400

        try:
            cost = float(data.get('cost', 0.0))
        except ValueError:
            return jsonify({'error': "Cost must be a valid number."}), 400

        if not isinstance(data['name'], str) or not data['name'].strip():
            return jsonify({'error': "Plan name cannot be empty."}), 400
        if data['billing_cycle'] not in ['monthly', 'yearly']:
            return jsonify({'error': "Billing cycle must be 'monthly' or 'yearly'."}), 400

        currency = data.get('currency', 'USD')
        if not Currency.query.filter_by(code=currency, active=True).first():
            return jsonify({'error': f"Unknown or inactive currency code '{currency}'."}), 400

        new_plan = SubscriptionPlan(
            name=data['name'],
            price=price,
            cost=cost,
            billing_cycle=data['billing_cycle'],
            status=data.get('status', 'active'),
            currency=currency
        )
        db.session.add(new_plan)
        db.session.commit()
        return jsonify({'message': 'Subscription plan added successfully!', 'plan': new_plan.to_dict()}), 201
    except IntegrityError as e:
        db.session.rollback()
        if "UNIQUE constraint failed" in str(e):
            return jsonify({'error': "A plan with this name already exists."}), 409 # Conflict
        traceback.print_exc()
        return jsonify({'error': f"Database integrity error: {str(e)}"}), 500
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': f"Error adding subscription plan: {str(e)}"}), 500

@app.route('/api/subscription_plans/<int:plan_id>', methods=['PUT'])
@jwt_required()
@admin_or_finance_required()
def update_subscription_plan(plan_id):
    try:
        plan = tenant_query(SubscriptionPlan).filter_by(id=plan_id).first()
        if not plan:
            return jsonify({'message': 'Subscription plan not found!'}), 404
        
        data = request.json
        plan.name = data.get('name', plan.name)
        plan.price = float(data.get('price', plan.price))
        plan.cost = float(data.get('cost', plan.cost))
        plan.billing_cycle = data.get('billing_cycle', plan.billing_cycle)
        plan.status = data.get('status', plan.status)
        if 'currency' in data:
            new_currency = data['currency']
            if not Currency.query.filter_by(code=new_currency, active=True).first():
                return jsonify({'error': f"Unknown or inactive currency code '{new_currency}'."}), 400
            plan.currency = new_currency

        db.session.commit()
        recalculate_estimated_profit(plan.tenant_id)
        return jsonify({'message': 'Subscription plan updated successfully!', 'plan': plan.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 400

@app.route('/api/subscription_plans/<int:plan_id>', methods=['DELETE'])
@jwt_required()
@admin_or_finance_required()
def delete_subscription_plan(plan_id):
    try:
        plan = tenant_query(SubscriptionPlan).filter_by(id=plan_id).first()
        if not plan:
            return jsonify({'message': 'Subscription plan not found!'}), 404
        
        tenant_query(UpstreamPlanLink).filter_by(subscription_plan_id=plan.id).delete()
        db.session.delete(plan)
        db.session.commit()
        return jsonify({'message': 'Subscription plan deleted successfully!'}), 200
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 400


def _parse_positive_amount(raw, field_name='amount'):
    """Coerce a payment-amount-like field to a strictly positive float, raising
    ValueError with a user-facing message if it's missing, non-numeric, zero,
    or negative. Shared by every endpoint that mutates a payment/discount/
    cost_override amount so a negative value can't silently become an
    unbounded credit or surcharge. Refunds/adjustments are NOT made through
    these fields -- they go through the dedicated refund endpoint instead."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f'{field_name} must be a valid number.')
    if not math.isfinite(value):
        raise ValueError(f'{field_name} must be a valid number.')
    if value <= 0:
        raise ValueError(f'{field_name} must be greater than zero.')
    return value


@app.route('/api/payments', methods=['POST'])
@jwt_required()
@subscription_desk_required()
@no_double_submit
def add_payment():
    pending_notifications = []
    data = request.json

    # Validate required fields
    # Validate required fields
    if 'customer_id' not in data or 'amount' not in data or 'reason' not in data:
        return jsonify({'error': 'Missing required fields: customer_id, amount, and reason'}), 400

    # Parse the date field
    try:
        payment_date = datetime.strptime(data.get('date'), '%Y-%m-%d') if data.get('date') else datetime.now(timezone.utc)
    except ValueError:
        return jsonify({'error': 'Invalid date format. Use YYYY-MM-DD.'}), 400

    # Fetch the customer to ensure it exists
    customer = tenant_query(Customer).filter_by(id=data['customer_id']).first()
    if not customer:
        return jsonify({'error': 'Customer not found!'}), 404

    try:
        try:
            payment_amount = _parse_positive_amount(data['amount'])
        except ValueError as ve:
            return jsonify({'error': str(ve)}), 400
        is_pre_payment = data.get('pre_payment', False)
        # A pre-payment is paid, a non-pre-payment (manual charge) is unpaid
        is_paid = is_pre_payment
        if is_paid and _is_cashier_only():
            return jsonify({'error': 'Your role cannot record a payment as received; '
                                     'add the charge, then collect it.'}), 403
        if is_paid:
            closed = _assert_day_open(_tenant_today())
            if closed:
                return closed

        # Multi-currency: lock the FX rate at creation time (see
        # docs/superpowers/specs/2026-08-27-multi-currency-accounting-design.md).
        # payment_date may be tz-aware (datetime.now(timezone.utc), the no-date
        # default above) while ExchangeRate.effective_at is naive -- normalize
        # before comparing.
        settings = get_tenant_settings(BusinessSettings, business_name="Default Business", address="", mobile="")
        subscription_plan = tenant_query(SubscriptionPlan).filter_by(id=customer.subscription_plan_id).first()
        payment_currency = subscription_plan.currency if subscription_plan else 'USD'
        fx_as_of = payment_date.replace(tzinfo=None) if payment_date.tzinfo else payment_date
        try:
            locked_rate = fx.get_rate(current_tenant_id(), payment_currency, settings.reporting_currency, as_of=fx_as_of)
        except fx.FxRateMissingError:
            return jsonify({'error': (
                f"No exchange rate on file for {payment_currency}->{settings.reporting_currency} "
                f"as of this payment's date; enter one under Settings -> Exchange Rates first.")}), 400

        # Create a new payment
        new_payment = Payment(
            customer_id=customer.id,
            amount=payment_amount,
            currency=payment_currency,
            fx_rate_to_reporting=locked_rate,
            reason=data['reason'],
            date=payment_date,
            pre_payment=is_pre_payment,
            paid=is_paid,
            paid_at=datetime.utcnow() if is_paid else None
        )
        db.session.add(new_payment)
        if not is_paid:
            _maybe_create_customer_payment_link(new_payment, customer, notify_later=pending_notifications)

        # Update customer balance based on payment status
        if is_paid: # If payment is received, increase balance (less owed, or more credit)
            customer.balance += payment_amount
        else: # If payment is pending/owed, decrease balance (more owed)
            customer.balance -= payment_amount

        apply_customer_balance_to_unpaid_payments(customer, notify_later=pending_notifications)

        db.session.commit()
        _dispatch_customer_notifications(pending_notifications)

        return jsonify({
            'message': 'Payment added successfully!',
            'payment': {
                'id': new_payment.id,
                'customer_id': new_payment.customer_id,
                'amount': float(new_payment.amount),
                'paid': new_payment.paid,
                'date': new_payment.date.strftime('%Y-%m-%d'),
                'pre_payment': new_payment.pre_payment,
                'customer_name': customer.name,
                'customer_address': customer.address
            },
            'customer_new_balance': float(customer.balance)
        }), 201
        
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 400


def _is_scoped_collector():
    """Field collectors see their own outstanding cash; office roles keep full access."""
    roles = _jwt_roles()
    return 'collector' in roles and not any(r in roles for r in ('admin', 'finance', 'cashier'))


@app.route('/api/payments/collectors', methods=['GET'])
@jwt_required()
@subscription_desk_required()
def get_payment_collectors():
    users = tenant_query(User).order_by(User.username).all()
    return jsonify([
        {'id': user.id, 'username': user.username,
         'full_name': getattr(user, 'full_name', None) or user.username}
        for user in users
        if {'collector', 'cashier'}.intersection(
            r.strip().lower() for r in (user.role or '').split(','))
    ])


@app.route('/api/payments/totals', methods=['GET'])
@app.route('/api/payments', methods=['GET'])
@jwt_required()
def get_payments():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 999, type=int)
    customer_id = request.args.get('customer_id')
    status = request.args.get('status')
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')
    paid_date_start = request.args.get('paid_date_start')
    paid_date_end = request.args.get('paid_date_end')
    search_query = request.args.get('search_query')
    collected_by = request.args.get('collected_by', '')
    collected_date = request.args.get('collected_date')

    query = tenant_query(Payment).join(Customer)
    query = query.options(db.joinedload(Payment.customer))

    if customer_id:
        query = query.filter(Payment.customer_id == customer_id)
    if _is_scoped_collector():
        user = _current_user()
        if not user:
            return jsonify(msg="User not found"), 404
        query = query.filter(
            Payment.paid.is_(False), Payment.is_refund.is_(False),
            db.or_(Payment.collected.is_(False),
                   db.and_(Payment.collected.is_(True), Payment.collected_by_id == user.id)))
    else:
        if status:
            query = query.filter(Payment.paid == (status == 'paid'))
        if start_date:
            query = query.filter(Payment.date >= datetime.strptime(start_date, '%Y-%m-%d'))
        if end_date:
            query = query.filter(Payment.date <= datetime.strptime(end_date, '%Y-%m-%d'))
        if paid_date_start:
            query = query.filter(Payment.paid_at >= datetime.strptime(paid_date_start, '%Y-%m-%d'))
        if paid_date_end:
            query = query.filter(Payment.paid_at <= datetime.strptime(paid_date_end, '%Y-%m-%d').replace(hour=23, minute=59, second=59))
        try:
            collector_id = int(collected_by)
        except ValueError:
            collector_id = None
        if collected_by == 'all' or collector_id is not None:
            query = query.filter(Payment.collected.is_(True), Payment.paid.is_(False),
                                 Payment.is_refund.is_(False))
            if collector_id is not None:
                query = query.filter(Payment.collected_by_id == collector_id)
        if collected_date:
            collected_start = datetime.strptime(collected_date, '%Y-%m-%d')
            query = query.filter(Payment.collected_at >= collected_start)
            # The last representable day has no next midnight.
            if collected_start.date() != datetime.max.date():
                query = query.filter(Payment.collected_at < collected_start + timedelta(days=1))
    if search_query:
        # 🔥 Add search filter (case-insensitive)
        query = query.filter(Customer.name.ilike(f"%{search_query}%"))

    # Totals over EVERYTHING matching the filters above (not just this page),
    # so e.g. "collected today" shows its real sum. Amounts are converted to
    # the reporting currency with each payment's locked rate, like the other
    # reports.
    totals = _payment_totals(query)
    if request.path.endswith('/totals'):
        return jsonify({'totals': totals})

    # Sorting payments
    sort_by = request.args.get('sort_by', 'billed_date')
    sort_desc = request.args.get('sort_desc', 'true').lower() == 'true'

    if sort_by == 'name':
        order_col = Customer.name
    elif sort_by == 'paid_date':
        order_col = Payment.collected_at
    else:
        order_col = Payment.date

    if sort_desc:
        query = query.order_by(order_col.desc())
    else:
        query = query.order_by(order_col.asc())
    
    # Eager load relationships for the new fields
    query = query.options(db.joinedload(Payment.collected_by))
    query = query.options(db.joinedload(Payment.received_by))
    query = query.options(db.joinedload(Payment.reverted_by))
    
    #payments = query.all()
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    return jsonify({
        'payments': [_serialize_payment(p) for p in pagination.items],
        'total': pagination.total,
        'pages': pagination.pages,
        'current_page': page,
        'totals': totals})


def _serialize_payment(p):
    return {
        'id': p.id,
        'customer_id': p.customer_id,
        'amount': float(p.amount),
        'currency': p.currency,
        'paid': p.paid,
        'date': p.date.strftime('%Y-%m-%d'),
        'paid_at': p.paid_at.strftime('%Y-%m-%d %H:%M:%S') if p.paid_at else None,
        'collected': p.collected,
        'collected_at': p.collected_at.strftime('%Y-%m-%d %H:%M:%S') if p.collected_at else None,
        'collected_amount': float(p.collected_amount) if p.collected_amount is not None else None,
        'collected_by': p.collected_by.username if p.collected_by else None,
        'received_by': p.received_by.username if p.received_by else None,
        'collected_via': p.collected_via,
        'whish_transaction_number': p.whish_transaction_number,
        'pre_payment': p.pre_payment,
        'reason': p.reason,
        'is_gratis': p.is_gratis,
        'gratis_note': p.gratis_note,
        'is_refund': p.is_refund,
        'refund_reason': p.refund_reason,
        'settled_from_credit': bool(p.settled_from_credit),
        'reverted_at': p.reverted_at.strftime('%Y-%m-%d %H:%M:%S') if p.reverted_at else None,
        'reverted_by': p.reverted_by.username if p.reverted_by else None,
        'revert_reason': p.revert_reason,
        'customer_name': p.customer.name,
        'customer_address': p.customer.address,
        'customer_phone': p.customer.phone,
        'message_fields': wa_messages.customer_values(p.customer),
    }


def _payment_totals(filtered_query):
    """Count + amount per bucket for an already-filtered Payment query:
    - collected: collected (whether or not finance has confirmed it since),
      summed by the amount actually collected; `awaiting` is the part not
      yet confirmed as paid;
    - uncollected: not collected and not paid;
    - unpaid: everything not yet paid (collected-awaiting + uncollected);
    - paid: confirmed paid, excluding gratis (no money changed hands), net of
      refunds -- a refund row subtracts its amount and isn't counted as a
      payment. A reverted refund (unpaid) is in no bucket: it isn't a bill."""
    rate = func.coalesce(Payment.fx_rate_to_reporting, 1)
    due = Payment.amount * rate
    got = func.coalesce(Payment.collected_amount, Payment.amount) * rate
    is_paid = Payment.paid.is_(True)
    is_refund = Payment.is_refund.is_(True)
    not_refund = db.or_(Payment.is_refund.is_(False), Payment.is_refund.is_(None))
    not_paid = db.and_(db.or_(Payment.paid.is_(False), Payment.paid.is_(None)), not_refund)
    is_collected = db.and_(Payment.collected.is_(True), not_refund)
    not_collected = db.or_(Payment.collected.is_(False), Payment.collected.is_(None))
    not_gratis = db.or_(Payment.is_gratis.is_(False), Payment.is_gratis.is_(None))

    def bucket(cond, value, counted=None):
        counted = cond if counted is None else counted
        return (func.coalesce(func.sum(db.case((counted, 1), else_=0)), 0),
                func.coalesce(func.sum(db.case((cond, value), else_=0)), 0))

    paid_cond = db.and_(is_paid, not_gratis)
    columns = []
    for cond, value, counted in (
        (is_collected, got, None),
        (db.and_(is_collected, not_paid), got, None),
        (db.and_(not_collected, not_paid), due, None),
        (not_paid, due, None),
        # Amount = money received: a bill paid out of the customer's credit is
        # counted as a paid bill but adds nothing (the prepayment behind it is
        # already in this total).
        (paid_cond, db.case((is_refund, -due), (Payment.settled_from_credit.is_(True), 0), else_=due),
         db.and_(paid_cond, not_refund)),
    ):
        columns.extend(bucket(cond, value, counted))

    row = filtered_query.order_by(None).with_entities(*columns).one()
    vals = [float(v or 0) for v in row]
    pairs = [{'count': int(vals[i]), 'amount': round(vals[i + 1], 2)} for i in range(0, len(vals), 2)]
    collected, awaiting, uncollected, unpaid, paid = pairs
    collected['awaiting_count'] = awaiting['count']
    collected['awaiting_amount'] = awaiting['amount']
    settings = tenant_query(BusinessSettings).first()
    return {
        'collected': collected,
        'uncollected': uncollected,
        'unpaid': unpaid,
        'paid': paid,
        'currency': (settings.reporting_currency if settings else 'USD'),
    }


def _detach_payment_dependents(payment):
    """Clear rows that FK-reference this payment but aren't cascade-deleted with
    it, so the delete doesn't hit a ForeignKeyViolation on Postgres (SQLite
    doesn't enforce FKs by default, so this only ever bit in production).
    GeneratedReceipt is a 1:1 snapshot of the payment -- delete it too, it's
    meaningless without its source. AddonPurchase.payment_id is nullable and
    represents a real purchase record independent of this payment -- unlink
    rather than delete it."""
    GeneratedReceipt.query.filter_by(payment_id=payment.id).delete()
    AddonPurchase.query.filter_by(payment_id=payment.id).update({'payment_id': None})


@app.route('/api/payments/<int:payment_id>', methods=['DELETE'])
@jwt_required()
@admin_or_finance_required()
def delete_payment(payment_id):
    try:
        payment = tenant_query(Payment).filter_by(id=payment_id).first()
        if not payment:
            return jsonify({'message': 'Payment not found!'}), 404

        closed = _assert_day_open(_payment_flow_day(payment))
        if closed:
            return closed

        # Get customer to update their balance
        customer = tenant_query(Customer).filter_by(id=payment.customer_id).first()
        if not customer:
            return jsonify({'message': 'Customer not found for this payment!'}), 404

        # Reverse the balance effect of this payment
        customer.balance += _balance_delta_on_delete(payment)

        _detach_payment_dependents(payment)
        withdrawn = _credit_withdrawn_by_removing(payment)

        # Delete the payment
        db.session.delete(payment)
        db.session.flush()
        reopen_bills_no_longer_covered_by_credit(customer, withdrawn)
        db.session.commit()

        return jsonify({
            'message': 'Payment deleted successfully!',
            'customer_new_balance': float(customer.balance)
        }), 200

    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


def month_key(column):
    """Cross-dialect 'YYYY-MM' grouping key for a DateTime column. SQLite has a
    native strftime() function; PostgreSQL does not (it uses to_char instead).
    Every report endpoint groups by month, so this one helper keeps them working
    on both the SQLite test/dev database and the Postgres production database."""
    if db.engine.dialect.name == 'postgresql':
        return func.to_char(column, 'YYYY-MM')
    return func.strftime('%Y-%m', column)


# --- One definition of revenue ------------------------------------------------
# Every figure called revenue / income / sales comes from the helpers below, so
# the dashboard, the reports and the Payments page cannot drift apart again:
#   - money counts when it was received (paid_at; the bill date only for old
#     rows that have no paid_at), on the business's own calendar -- a payment
#     taken at 01:00 Beirut time on the 1st belongs to the new month, not to
#     the previous one as its UTC timestamp says;
#   - prepayments count when received; a bill later paid out of that credit is
#     NOT counted again; gratis bills bring no money; a refund subtracts, in
#     the month it was paid out.

def _customer_income_conditions():
    return (Payment.paid.is_(True), Payment.is_gratis.isnot(True), Payment.settled_from_credit.isnot(True))


def _report_days(start_str, end_str):
    """(start_day, end_day) business-local dates from a report's query strings.
    Accepts 'YYYY-MM-DD' or the full ISO instant a browser's toISOString()
    sends (taken as the business-local day that instant falls on). Either may
    be missing -> None."""
    def one(raw):
        if not raw:
            return None
        if len(raw) == 10:
            return datetime.strptime(raw, '%Y-%m-%d').date()
        dt = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return _inst_day(dt)
    return one(start_str), one(end_str)


def _instant_bounds(start_day, end_day):
    """Naive-UTC [from, until) covering business-local days start_day..end_day
    inclusive, for columns that hold real instants (paid_at, collected_at...)."""
    zone = _tenant_zone()
    return (_local_day_start_utc(zone, start_day) if start_day else None,
            _local_day_start_utc(zone, end_day + timedelta(days=1)) if end_day else None)


def _local_month(dt):
    """Business-local 'YYYY-MM' of a stored timestamp (a midnight value is a
    typed calendar date and is taken as the date it names)."""
    return _cal_day(dt).strftime('%Y-%m')


def _customer_income_query(start_day=None, end_day=None):
    """The Payment rows that are customer income between two business-local
    days (inclusive; either may be None)."""
    when = func.coalesce(Payment.paid_at, Payment.date)
    q = tenant_query(Payment).filter(*_customer_income_conditions())
    since, until = _instant_bounds(start_day, end_day)
    if since is not None:
        q = q.filter(when >= since)
    if until is not None:
        q = q.filter(when < until)
    return q


def _customer_income_by_month(start_day=None, end_day=None):
    """{'YYYY-MM': net customer income}, months on the business calendar."""
    out = {}
    rows = _customer_income_query(start_day, end_day).with_entities(
        Payment.paid_at, Payment.date, Payment.amount, Payment.is_refund, Payment.fx_rate_to_reporting)
    for paid_at, billed, amount, is_refund, rate in rows:
        value = float(amount) * float(rate or 1)
        month = _local_month(paid_at or billed)
        out[month] = out.get(month, 0.0) + (-value if is_refund else value)
    return out


# New Report Routes
@app.route('/api/reports/total-sales', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_total_sales():
    total_sales = _customer_income_by_month()
    return jsonify([{'month': month, 'value': total_sales[month]} for month in sorted(total_sales)])

@app.route('/api/reports/unpaid-payments', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_unpaid_payments():
    unpaid_payments = db.session.query(
        month_key(Payment.date).label('month'),
        func.sum(Payment.amount * Payment.fx_rate_to_reporting).label('unpaid')
    ).filter(
        Payment.tenant_id == current_tenant_id(),
        Payment.paid == False
    ).group_by('month').all()

    return jsonify([{
        'month': payment.month,
        'value': float(payment.unpaid or 0.0)
    } for payment in unpaid_payments])

@app.route('/api/reports/customer-whish-payments', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def customer_whish_payments_report():
    has_links = modules.is_enabled(db.session.get(Tenant, current_tenant_id()), 'whish_payments')
    query = tenant_query(CustomerPaymentLink).join(Customer).options(
        db.contains_eager(CustomerPaymentLink.customer)
    )
    status = request.args.get('status')
    start_date_str = request.args.get('start_date')
    end_date_str = request.args.get('end_date')
    # Frontend sends full ISO-8601 datetimes (toISOString()), not plain
    # 'YYYY-MM-DD' -- parse the same way get_financial_report/get_revenue_report do.
    start_date = datetime.fromisoformat(start_date_str.replace('Z', '+00:00')).replace(tzinfo=None) if start_date_str else None
    end_date = datetime.fromisoformat(end_date_str.replace('Z', '+00:00')).replace(tzinfo=None) if end_date_str else None
    if status:
        query = query.filter(CustomerPaymentLink.status == status)
    if start_date:
        query = query.filter(CustomerPaymentLink.created_at >= start_date)
    if end_date:
        query = query.filter(CustomerPaymentLink.created_at <= end_date)
    query = query.order_by(CustomerPaymentLink.created_at.desc())

    rows = []
    # Tenants without whish_payments keep their manual-transfer history but
    # never see payment-link rows.
    if has_links and status != 'manual_transfer':
        for link in query.all():
            d = link.to_dict()
            d['customer_name'] = link.customer.name
            d['customer_phone'] = link.customer.phone
            d['source'] = 'payment_link'
            rows.append(d)

    # Money sent straight to the business's Whish account (marked by staff,
    # see set_payment_method) -- no payment link behind it, but still Whish
    # money, so it belongs in this report. Filtered by when it was received.
    if not status or status == 'manual_transfer':
        received_at = func.coalesce(Payment.collected_at, Payment.paid_at)
        transfers = tenant_query(Payment).filter(
            Payment.collected_via == 'whish_transfer',
            Payment.is_refund.isnot(True),
            _payment_not_reverted(),
        ).options(db.joinedload(Payment.customer))
        if start_date:
            transfers = transfers.filter(received_at >= start_date)
        if end_date:
            transfers = transfers.filter(received_at <= end_date)
        for p in transfers.all():
            when = p.collected_at or p.paid_at
            amount = p.collected_amount if (p.collected and not p.paid and p.collected_amount) else p.amount
            rows.append({
                'id': f'transfer_{p.id}',
                'customer_id': p.customer_id,
                'payment_id': p.id,
                'amount': float(amount),
                'currency': p.currency,
                'whish_transaction_number': p.whish_transaction_number,
                'status': 'manual_transfer',
                'created_at': when.strftime('%Y-%m-%d %H:%M:%S') if when else None,
                'expires_at': None,
                'completed_at': p.paid_at.strftime('%Y-%m-%d %H:%M:%S') if p.paid_at else None,
                'customer_name': p.customer.name if p.customer else '',
                'customer_phone': p.customer.phone if p.customer else '',
                'source': 'manual_transfer',
            })
        rows.sort(key=lambda r: r.get('created_at') or '', reverse=True)
    return jsonify({"links": rows}), 200

@app.route('/api/reports/customer-numbers', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_customer_numbers():
    customer_numbers = db.session.query(
        month_key(Customer.subscription_start_date).label('month'),
        func.count(Customer.id).label('customers')
    ).filter(
        Customer.tenant_id == current_tenant_id()
    ).group_by('month').all()

    return jsonify([{
        'month': num.month,
        'value': num.customers
    } for num in customer_numbers])

def _mark_payment_fully_paid(payment, customer, current_user=None):
    """Mutate payment+customer to record a full (non-partial) payment. Caller
    commits. Returns the amount received in this transaction. Shared by the
    single-item and bulk mark_paid endpoints so the logic lives in one place.
    current_user is optional so a customer-initiated Whish callback (no staff
    involved) can call this too -- see
    docs/superpowers/plans/2026-08-27-tenant-whish-customer-payments.md, the
    amendment note at the end of Task 9."""
    amount_received = payment.amount
    customer.balance += payment.amount
    payment.paid = True
    payment.paid_at = datetime.utcnow()
    if current_user:
        payment.received_by_id = current_user.id
    # DON'T set amount to 0 - keep original amount
    return amount_received


def _maybe_restore_mikrotik_access(customer):
    """Call after a payment/gratis commit that just settled a debt for a
    customer linked to a NetworkDevice -- re-enables their /ppp/secret if (and
    only if) it's currently disabled. Never called from anywhere that only
    mechanically advances the billing cycle (_renew_subscription_core) without
    money actually changing hands; see
    docs/superpowers/specs/2026-08-12-network-enforcement-design.md.

    Always runs after the caller's own commit -- never raises, never undoes or
    blocks the billing side. Returns a small status dict for the caller to
    fold into its response if useful, or None if there was nothing to do."""
    if not customer.network_device_id:
        return None
    try:
        device = tenant_query(NetworkDevice).filter_by(id=customer.network_device_id).first()
        if not device or not customer.pppoe_username:
            return None
        if _tenant_access_mode() == 'agent':
            # Deliberately does NOT read secret_status first, unlike direct
            # mode below. This runs after every settling payment on a single
            # synchronous worker, and the read would cost a second agent round
            # trip on the billing path. Re-enabling an already-enabled secret
            # is a no-op on RouterOS, so the pointless write is the cheaper of
            # the two. requested_by_user_id stays null -- nobody clicked this.
            allowed, why = _agent_can_write(tenant_query(NetworkAgent).first())
            if not allowed:
                return {'attempted': False, 'ok': False, 'message': why}
            job, error = _create_device_job(
                device, 'unsuspend_secret', {'pppoe_username': customer.pppoe_username},
                commit=False)
            if error:
                return {'attempted': False, 'ok': False, 'message': error}
            _record_write_audit(customer, device, 'unsuspend', 'queued', job_id=job.id)
            db.session.commit()
            return {'attempted': True, 'queued': True, 'ok': True, 'message': None}
        ok, status = mikrotik.get_secret_status(device, customer.pppoe_username)
        if not ok:
            return {'attempted': True, 'ok': False, 'message': status}
        if status != 'disabled':
            return None  # already enabled (or not_found) -- nothing to restore
        ok, message = mikrotik.set_secret_enabled(device, customer.pppoe_username, True)
        _record_write_audit(customer, device, 'unsuspend', 'ok' if ok else 'failed',
                            message=message)
        db.session.commit()
        return {'attempted': True, 'ok': ok, 'message': message}
    except Exception as e:
        db.session.rollback()
        logging.error(f"Mikrotik re-enable check failed for customer {customer.id}: {e}")
        return {'attempted': True, 'ok': False, 'message': str(e)}


def _compute_upstream_drift(customer):
    """Compare ServiceBills' own subscription_expiry_date against the last
    upstream_actual_expiry synced from the portal. Computed on every read,
    never stored -- always consistent with whatever the two dates currently
    are. Returns None if nothing has been synced yet or the two dates match;
    otherwise {'severity': 'info'|'alert', 'days': <positive int>}.

    'info' means the upstream has MORE runway than ServiceBills' billing
    cycle (e.g. staff manually topped up on the portal) -- harmless.
    'alert' means the upstream expires SOONER than ServiceBills' billing
    cycle -- a real risk the customer could be cut off despite showing
    paid/active in ServiceBills. See
    docs/superpowers/specs/2026-08-22-upstream-status-sync-design.md."""
    if not customer.upstream_actual_expiry or not customer.subscription_expiry_date:
        return None
    delta_days = (customer.upstream_actual_expiry.date() - customer.subscription_expiry_date.date()).days
    if delta_days > 0:
        return {'severity': 'info', 'days': delta_days}
    if delta_days < 0:
        return {'severity': 'alert', 'days': abs(delta_days)}
    return None


@app.route('/api/payments/<int:payment_id>/mark_paid', methods=['PUT'])
@jwt_required()
def mark_payment_as_paid(payment_id):
    current_username = get_jwt_identity()
    current_user = User.query.filter_by(username=current_username).first()
    
    data = request.json
    payment = tenant_query(Payment).filter_by(id=payment_id).first()

    if not payment:
        return jsonify({'message': 'Payment not found!'}), 404

    customer = tenant_query(Customer).filter_by(id=payment.customer_id).first()
    if not customer:
        db.session.rollback()
        return jsonify({'message': 'Customer not found for this payment!'}), 404

    if payment.is_refund:
        # Only refund_payment settles a refund; a reverted one stays voided.
        return jsonify({'message': 'A refund cannot be marked paid -- issue a new refund instead.'}), 400

    pending_notifications = []
    try:
        action = data.get('action', 'pay') # 'collect' or 'pay'
        roles = [r.strip().lower() for r in current_user.role.split(',')]
        is_admin_or_finance = 'admin' in roles or 'finance' in roles
        is_collector = 'collector' in roles or 'cashier' in roles or is_admin_or_finance

        if action == 'collect':
            if not is_collector:
                return jsonify({'message': 'Unauthorized to collect payments.'}), 403
            if payment.paid:
                # Re-collecting would restamp collected_at = now (moving the
                # money to today in the cash flow, out of a possibly closed
                # day) and overwrite who collected it and how.
                return jsonify({'message': 'This payment is already paid.'}), 400
            closed = _assert_day_open(_tenant_today())  # collecting stamps collected_at = now
            if closed:
                return closed

            # How the money arrived, chosen by whoever collects it: cash
            # (default) or a transfer straight to the business's Whish account
            # -- same values as set_payment_method, which finance can still use
            # to correct it afterwards.
            method = (data.get('method') or 'cash').strip().lower()
            if method not in PAYMENT_METHODS_STAFF_SETTABLE:
                return jsonify({'message': "method must be 'cash' or 'whish_transfer'."}), 400
            if method == 'whish_transfer':
                payment.collected_via = 'whish_transfer'
                payment.whish_transaction_number = (data.get('reference') or '').strip()[:64] or None
            elif payment.collected_via == 'whish_transfer':
                payment.collected_via = None
                payment.whish_transaction_number = None

            # Save the collected amount
            partial_payment_flag = data.get('partial_payment', False)
            if partial_payment_flag:
                try:
                    payment.collected_amount = _parse_positive_amount(data.get('partial_amount', payment.amount))
                except ValueError as ve:
                    return jsonify({'message': str(ve)}), 400
            else:
                payment.collected_amount = payment.amount
            
            payment.collected = True
            payment.collected_at = datetime.utcnow()
            payment.collected_by_id = current_user.id
            db.session.commit()
            
            # Calculate total unconfirmed collected payments for this customer
            unconfirmed_collected_total = db.session.query(
                func.coalesce(func.sum(Payment.collected_amount), 0.0)
            ).filter_by(
                customer_id=customer.id,
                collected=True,
                paid=False
            ).scalar()

            effective_balance = float(customer.balance) + float(unconfirmed_collected_total)
            
            _dispatch_customer_notifications([_customer_whatsapp_sender(customer, 'payment_paid', {
                'amount': payment.collected_amount,
                'balance': effective_balance,
            })])

            return jsonify({
                'message': 'Payment marked as collected!',
                'paid': payment.paid,
                'collected': payment.collected,
                'payment': _serialize_payment(payment)
            })
            
        # Otherwise, action is 'pay' (confirm receipt / fully paid)
        if not is_admin_or_finance:
            return jsonify({'message': 'Unauthorized to mark payments as fully paid. Only finance or admin can do this.'}), 403
        if not payment.paid and payment.collected_at is None:
            # Brand-new money dated now. A payment already collected on an
            # earlier (possibly closed) day is the allowed late confirm: it
            # lands on its collection day and shows as "changed after close".
            closed = _assert_day_open(_tenant_today())
            if closed:
                return closed

        partial_payment_flag = data.get('partial_payment', False)
        if partial_payment_flag:
            try:
                partial_amount_received = _parse_positive_amount(data.get('partial_amount', 0), 'partial_amount')
            except ValueError as ve:
                return jsonify({'message': str(ve)}), 400
        else:
            partial_amount_received = 0.0

        # Store the original amount before any modifications
        original_payment_amount = payment.amount
        # A collected card already sent the customer payment_paid at collect time.
        already_notified = bool(payment.collected)
        amount_received_in_this_transaction = 0.0

        if partial_payment_flag:
            # Phase 3 fix: this branch used to mutate unconditionally, unlike
            # the full-payment branch below (which already guarded on
            # `not payment.paid`). Two near-simultaneous partial-payment
            # requests for the same payment could both read `paid=False`
            # before either committed, and both credit customer.balance and
            # create a "remaining amount" row -- a real double-submission
            # bug (double-click, retried request), not just a race under
            # adversarial timing. Guarding here makes a repeated request on
            # an already-paid payment a safe no-op, matching the full-payment
            # branch's existing contract.
            if not payment.paid:
                if partial_amount_received >= payment.amount:
                    # Full payment via partial amount input
                    amount_received_in_this_transaction = payment.amount
                    customer.balance += payment.amount
                    payment.paid = True
                    payment.paid_at = datetime.utcnow()
                    payment.received_by_id = current_user.id
                    # DON'T set amount to 0 - keep original amount for revenue tracking
                else:
                    # Actual partial payment
                    amount_received_in_this_transaction = partial_amount_received
                    customer.balance += partial_amount_received
                    # Create a new payment record for the remaining amount
                    remaining_amount = payment.amount - partial_amount_received

                    # Mark original as paid (keeping original amount)
                    payment.amount = partial_amount_received
                    payment.paid = True
                    payment.paid_at = datetime.utcnow()
                    payment.received_by_id = current_user.id

                    # Create new payment record for remaining balance if greater than 0
                    if remaining_amount > 0:
                        remaining_payment = Payment(
                            customer_id=payment.customer_id,
                            amount=remaining_amount,
                            paid=False,
                            date=payment.date,
                            pre_payment=payment.pre_payment
                        )
                        db.session.add(remaining_payment)
                        _maybe_create_customer_payment_link(remaining_payment, customer, notify_later=pending_notifications)

        else: # Full payment
            if not payment.paid:
                amount_received_in_this_transaction = _mark_payment_fully_paid(payment, customer, current_user)

        db.session.commit()

        mikrotik_result = _maybe_restore_mikrotik_access(customer)

        if amount_received_in_this_transaction > 0 and not already_notified:
            pending_notifications.append(_customer_whatsapp_sender(customer, 'payment_paid', {
                'amount': float(amount_received_in_this_transaction),
                'balance': float(customer.balance),
            }))
        _dispatch_customer_notifications(pending_notifications)

        return jsonify({
            'message': 'Payment updated successfully!',
            'payment': _serialize_payment(payment),
            'remaining_amount': 0.0 if payment.paid else float(payment.amount),
            'paid': payment.paid,
            'customer_new_balance': float(customer.balance),
            'amount_received_in_this_transaction': float(amount_received_in_this_transaction),
            'mikrotik': mikrotik_result
        })
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 400


PAYMENT_METHODS_STAFF_SETTABLE = ('cash', 'whish_transfer')


# --- Customer-level money handling: one amount across many bills -------------
# See docs/superpowers/specs/2026-10-05-receive-payment-and-statement-design.md.

def _bills_starting_with(bills, first_payment_id):
    """`bills` (oldest first) with the one the user clicked moved to the front."""
    if not first_payment_id:
        return bills
    first = [b for b in bills if b.id == first_payment_id]
    return first + [b for b in bills if b.id != first_payment_id]


def _apply_method(row, method, reference):
    if method == 'whish_transfer':
        row.collected_via = 'whish_transfer'
        row.whish_transaction_number = reference
    elif row.collected_via == 'whish_transfer':
        row.collected_via = None
        row.whish_transaction_number = None


def _confirm_bill(bill, customer, user, portion=None, notify_later=None):
    """Confirm money received for `bill` -- all of it, or `portion` of it
    (splitting off an unpaid remainder, exactly like a partial Confirm
    Receipt). Credits the balance by what was received. Returns that."""
    amount = float(bill.amount)
    if portion is not None and portion + _MONEY_EPS < amount:
        _split_bill(bill, round(portion, 4), customer, notify_later=notify_later)
        amount = float(bill.amount)
    customer.balance = float(customer.balance or 0) + amount
    bill.paid = True
    bill.paid_at = datetime.utcnow()
    bill.received_by_id = user.id
    return amount


def _receive_customer_payment(customer, amount, user, method, reference, first_payment_id, notify_later=None):
    """Admin/finance received `amount` from the customer: pay their bills
    oldest first (the clicked one first), split the last partly covered one,
    and keep anything left over as credit (a paid prepayment row). Returns
    (bills_paid, credit_added). Raises fx.FxRateMissingError before touching
    anything if credit would be left and no exchange rate is on file."""
    bills = _bills_starting_with(_open_bills(customer), first_payment_id)
    credit = round(amount - sum(float(b.amount) for b in bills), 4)
    credit = credit if credit > _MONEY_EPS else 0.0
    # Resolve the credit row's currency/FX up front: get_tenant_settings may
    # commit (to create a missing settings row), which must not happen with
    # half the bills already marked paid.
    credit_fx = _credit_currency_and_rate(customer) if credit else None

    remaining = amount
    paid_count = 0
    # No autoflush mid-way: the whole receipt lands as one flush, so the
    # customer statement shows one row for it, not one per bill.
    with db.session.no_autoflush:
        for bill in bills:
            if remaining <= _MONEY_EPS:
                break
            received = _confirm_bill(bill, customer, user, portion=min(remaining, float(bill.amount)),
                                     notify_later=notify_later)
            _apply_method(bill, method, reference)
            remaining -= received
            paid_count += 1
        if credit:
            currency, rate = credit_fx
            now = datetime.utcnow()
            row = Payment(customer_id=customer.id, amount=credit, currency=currency, fx_rate_to_reporting=rate,
                          reason='Payment received (credit)', date=now, paid=True, paid_at=now,
                          pre_payment=True, received_by_id=user.id)
            _apply_method(row, method, reference)
            db.session.add(row)
            customer.balance = float(customer.balance or 0) + credit
    db.session.flush()
    # Settlement queries open bills from the database, so it runs after the flush.
    apply_customer_balance_to_unpaid_payments(customer, notify_later=notify_later)
    return paid_count, credit


def _credit_currency_and_rate(customer):
    """Currency and locked FX rate for a credit (prepayment) row, the same way
    add_payment locks them."""
    settings = get_tenant_settings(BusinessSettings, business_name="Default Business", address="", mobile="")
    plan = tenant_query(SubscriptionPlan).filter_by(id=customer.subscription_plan_id).first()
    currency = plan.currency if plan else 'USD'
    rate = fx.get_rate(current_tenant_id(), currency, settings.reporting_currency, as_of=datetime.utcnow())
    return currency, rate


def _collect_customer_payment(customer, amount, user, method, reference, first_payment_id):
    """A collector took `amount` from the customer: mark their uncollected
    bills collected oldest first (the clicked one first); the last one may be
    collected in part. No split and no balance change until it's confirmed --
    same as collecting a single card. Returns how many bills it touched."""
    now = datetime.utcnow()
    remaining = amount
    count = 0
    for bill in _bills_starting_with(_open_bills(customer, uncollected_only=True), first_payment_id):
        if remaining <= _MONEY_EPS:
            break
        take = min(remaining, float(bill.amount))
        bill.collected = True
        bill.collected_amount = round(take, 4)
        bill.collected_at = now
        bill.collected_by_id = user.id
        _apply_method(bill, method, reference)
        remaining -= take
        count += 1
    return count


def _customer_money_request(customer_id):
    customer = tenant_query(Customer).filter_by(id=customer_id).first()
    user = User.query.filter_by(username=get_jwt_identity()).first()
    return customer, user


@app.route('/api/customers/<int:customer_id>/receive-payment', methods=['POST'])
@jwt_required()
@no_double_submit
def receive_customer_payment(customer_id):
    """One amount for the whole customer instead of card by card.
    action 'pay' (admin/finance) confirms it straight away; 'collect'
    (collector/cashier too) records it as collected, awaiting confirmation."""
    customer, user = _customer_money_request(customer_id)
    if not customer:
        return jsonify({'message': 'Customer not found!'}), 404
    data = request.json or {}
    roles = _jwt_roles()
    is_admin_or_finance = 'admin' in roles or 'finance' in roles
    action = data.get('action', 'pay')
    if action not in ('pay', 'collect'):
        return jsonify({'message': "action must be 'pay' or 'collect'."}), 400
    if action == 'pay' and not is_admin_or_finance:
        return jsonify({'message': 'Only finance or admin can confirm money as received.'}), 403
    if action == 'collect' and not (is_admin_or_finance or 'collector' in roles or 'cashier' in roles):
        return jsonify({'message': 'Unauthorized to collect payments.'}), 403
    try:
        amount = _parse_positive_amount(data.get('amount'))
    except ValueError as ve:
        return jsonify({'message': str(ve)}), 400
    method = (data.get('method') or 'cash').strip().lower()
    if method not in PAYMENT_METHODS_STAFF_SETTABLE:
        return jsonify({'message': "method must be 'cash' or 'whish_transfer'."}), 400
    reference = (data.get('reference') or '').strip()[:64] or None
    first_payment_id = data.get('first_payment_id')

    closed = _assert_day_open(_tenant_today())
    if closed:
        return closed

    try:
        if action == 'collect':
            owed = sum(float(b.amount) for b in _open_bills(customer, uncollected_only=True))
            if amount > owed + _MONEY_EPS:
                return jsonify({'message': f'That is more than this customer owes (${owed:.2f}). '
                                           f'Collect up to that amount; record any extra at the office.'}), 400
            count = _collect_customer_payment(customer, amount, user, method, reference, first_payment_id)
            db.session.commit()
            unconfirmed = db.session.query(func.coalesce(func.sum(Payment.collected_amount), 0.0)).filter_by(
                customer_id=customer.id, collected=True, paid=False).scalar()
            _dispatch_customer_notifications([_customer_whatsapp_sender(customer, 'payment_paid', {
                'amount': amount, 'balance': float(customer.balance) + float(unconfirmed),
            })])
            return jsonify({'message': f'Collected ${amount:.2f} across {count} bill(s); awaiting confirmation.',
                            'bills': count, 'customer_new_balance': float(customer.balance)}), 200

        pending_notifications = []
        method_label = ' (Whish transfer)' if method == 'whish_transfer' else ''
        _note_balance_reason(customer, f"Payment received ${amount:.2f}{method_label}")
        try:
            count, credit = _receive_customer_payment(
                customer, amount, user, method, reference, first_payment_id, notify_later=pending_notifications)
        except fx.FxRateMissingError:
            db.session.rollback()
            return jsonify({'message': 'No exchange rate on file for this customer\'s currency; '
                                       'enter one under Settings -> Exchange Rates first.'}), 400
        db.session.commit()
        mikrotik = _maybe_restore_mikrotik_access(customer)
        pending_notifications.append(_customer_whatsapp_sender(customer, 'payment_paid', {
            'amount': amount, 'balance': float(customer.balance),
        }))
        _dispatch_customer_notifications(pending_notifications)
        msg = f'Received ${amount:.2f}: {count} bill(s) paid'
        if credit:
            msg += f', ${credit:.2f} kept as credit'
        return jsonify({'message': msg + '.', 'bills': count, 'credit_added': credit,
                        'amount_received_in_this_transaction': amount,
                        'customer_new_balance': float(customer.balance), 'mikrotik': mikrotik}), 200
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 400


@app.route('/api/customers/<int:customer_id>/confirm-collected', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
def confirm_collected_payments(customer_id):
    """Confirm every collected-but-unconfirmed bill of this customer at once:
    in full when the collected amount covers it, otherwise in part (the rest
    stays a new unpaid bill) -- the same thing Confirm Receipt does per card."""
    customer, user = _customer_money_request(customer_id)
    if not customer:
        return jsonify({'message': 'Customer not found!'}), 404
    bills = [b for b in _open_bills(customer) if b.collected]
    if not bills:
        return jsonify({'message': 'Nothing collected is waiting for confirmation.'}), 400
    try:
        pending_notifications = []
        total = 0.0
        _note_balance_reason(customer, f"Collected payments confirmed (${sum(float(b.collected_amount or b.amount) for b in bills):.2f})")
        with db.session.no_autoflush:  # one statement row for the whole confirmation
            for bill in bills:
                total += _confirm_bill(bill, customer, user, portion=float(bill.collected_amount or bill.amount),
                                       notify_later=pending_notifications)
        db.session.flush()
        apply_customer_balance_to_unpaid_payments(customer, notify_later=pending_notifications)
        db.session.commit()
        _dispatch_customer_notifications(pending_notifications)
        mikrotik = _maybe_restore_mikrotik_access(customer)
        return jsonify({'message': f'Confirmed ${total:.2f} across {len(bills)} bill(s).', 'bills': len(bills),
                        'amount_received_in_this_transaction': total,
                        'customer_new_balance': float(customer.balance), 'mikrotik': mikrotik}), 200
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 400


@app.route('/api/customers/<int:customer_id>/balance-log', methods=['GET'])
@jwt_required()
@subscription_desk_required()
def get_customer_balance_log(customer_id):
    if not tenant_query(Customer).filter_by(id=customer_id).first():
        return jsonify({'message': 'Customer not found!'}), 404
    logs = tenant_query(BalanceLog).filter_by(customer_id=customer_id).order_by(
        BalanceLog.created_at.desc(), BalanceLog.id.desc()).all()
    return jsonify([l.to_dict() for l in logs]), 200


def _lost_credit_rows_query():
    """Bills the pre-fix settlement paid automatically -- each of which also
    took its amount off the balance a second time. Paid, a real bill, no staff
    member / collector / Whish behind it, not settled by the fixed code, not
    reverted, and not reviewed yet. received_by_id has been set by every staff
    "paid" path since the first commit, so this pattern means auto-settled."""
    return tenant_query(Payment).filter(
        Payment.paid == True,
        Payment.pre_payment.isnot(True),
        Payment.is_gratis == False,
        Payment.is_refund == False,
        Payment.reverted_at.is_(None),
        Payment.received_by_id.is_(None),
        Payment.collected_by_id.is_(None),
        Payment.collected_via.is_(None),
        Payment.settled_from_credit == False,
        Payment.credit_review.is_(None),
        # The old settlement always stamped paid_at and never touched
        # `collected`; moving a customer under a reseller closes their bills
        # with collected=True / collected_amount=0 and nobody recorded --
        # that's a debt transfer, not lost credit.
        Payment.paid_at.isnot(None),
        Payment.collected.isnot(True),
    )


@app.route('/api/customers/credit-review', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_credit_review():
    rows = _lost_credit_rows_query().options(db.joinedload(Payment.customer)).order_by(
        Payment.customer_id, Payment.date).all()
    by_customer = {}
    for p in rows:
        c = by_customer.setdefault(p.customer_id, {
            'customer_id': p.customer_id,
            'customer_name': p.customer.name if p.customer else 'Unknown',
            'balance': float(p.customer.balance or 0) if p.customer else 0.0,
            'suggested_credit': 0.0,
            'bills': [],
        })
        c['suggested_credit'] = round(c['suggested_credit'] + float(p.amount), 4)
        c['bills'].append({'id': p.id, 'amount': float(p.amount), 'date': p.date.strftime('%Y-%m-%d'),
                           'settled_at': p.paid_at.strftime('%Y-%m-%d') if p.paid_at else None})
    customers = sorted(by_customer.values(), key=lambda c: -c['suggested_credit'])
    return jsonify({'customers': customers, 'count': len(customers)}), 200


@app.route('/api/customers/<int:customer_id>/credit-review', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
def resolve_credit_review(customer_id):
    """restore: give back what the old settlement took twice; dismiss: mark
    reviewed with no change (e.g. the balance was already fixed by hand)."""
    customer = tenant_query(Customer).filter_by(id=customer_id).first()
    if not customer:
        return jsonify({'message': 'Customer not found!'}), 404
    action = (request.json or {}).get('action')
    if action not in ('restore', 'dismiss'):
        return jsonify({'message': "action must be 'restore' or 'dismiss'."}), 400
    rows = _lost_credit_rows_query().filter(Payment.customer_id == customer_id).all()
    if not rows:
        return jsonify({'message': 'Nothing to review for this customer.'}), 400
    total = round(sum(float(p.amount) for p in rows), 4)
    try:
        for p in rows:
            p.credit_review = 'restored' if action == 'restore' else 'dismissed'
        if action == 'restore':
            _note_balance_reason(customer, f"Correction: credit lost to auto-settlement restored (${total:.2f})")
            customer.balance = float(customer.balance or 0) + total
            _ledger_note_manual(customer, 'customer', total,
                                f"Credit lost to auto-settlement restored (${total:.2f})")
            db.session.flush()
            apply_customer_balance_to_unpaid_payments(customer)
        db.session.commit()
        return jsonify({'message': (f'Restored ${total:.2f} to {customer.name}.' if action == 'restore'
                                    else f'Marked {customer.name} as reviewed.'),
                        'customer_new_balance': float(customer.balance)}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


@app.route('/api/payments/<int:payment_id>/method', methods=['PUT'])
@jwt_required()
def set_payment_method(payment_id):
    """Record how a collected/paid payment actually arrived: 'cash' (the
    default, collected_via NULL) or 'whish_transfer' (the customer sent it to
    the business's Whish account directly, not through a payment link).

    Admin/finance only: it moves the money out of (or back into) a
    collector's cash total on the daily cash report. Payments settled by the
    Whish gateway itself (collected_via='whish') can't be changed -- that
    record came from Whish, not from staff."""
    roles = _jwt_roles()
    if 'admin' not in roles and 'finance' not in roles:
        return jsonify({'message': 'Only finance or admin can change how a payment was received.'}), 403
    payment = tenant_query(Payment).filter_by(id=payment_id).first()
    if not payment:
        return jsonify({'message': 'Payment not found!'}), 404
    if not (payment.collected or payment.paid):
        return jsonify({'message': 'Only a collected or paid payment has a payment method.'}), 400
    if payment.is_gratis or payment.is_refund:
        return jsonify({'message': 'A gratis or refund entry has no payment method to change.'}), 400
    if payment.collected_via == 'whish':
        return jsonify({'message': 'This payment was settled through a Whish payment link; its method cannot be changed.'}), 400

    closed = _assert_day_open(_payment_flow_day(payment))
    if closed:
        return closed

    data = request.json or {}
    method = (data.get('method') or '').strip().lower()
    if method not in PAYMENT_METHODS_STAFF_SETTABLE:
        return jsonify({'message': "method must be 'cash' or 'whish_transfer'."}), 400
    reference = (data.get('reference') or '').strip()[:64] or None

    if method == 'whish_transfer':
        payment.collected_via = 'whish_transfer'
        payment.whish_transaction_number = reference
    else:
        payment.collected_via = None
        payment.whish_transaction_number = None
    db.session.commit()
    return jsonify({'message': 'Payment method updated.', 'payment_id': payment.id,
                    'payment': _serialize_payment(payment),
                    'collected_via': payment.collected_via,
                    'whish_transaction_number': payment.whish_transaction_number}), 200


@app.route('/api/payments/<int:payment_id>/mark_gratis', methods=['PUT'])
@jwt_required()
def mark_payment_gratis(payment_id):
    current_username = get_jwt_identity()
    current_user = User.query.filter_by(username=current_username).first()

    payment = tenant_query(Payment).filter_by(id=payment_id).first()
    if not payment:
        return jsonify({'message': 'Payment not found!'}), 404

    roles = [r.strip().lower() for r in current_user.role.split(',')]
    if 'admin' not in roles and 'finance' not in roles:
        return jsonify({'message': 'Unauthorized. Only finance or admin can mark a payment gratis.'}), 403

    if payment.paid:
        return jsonify({'message': 'Payment is already settled and cannot be marked gratis.'}), 400

    customer = tenant_query(Customer).filter_by(id=payment.customer_id).first()
    if not customer:
        return jsonify({'message': 'Customer not found for this payment!'}), 404

    data = request.json or {}
    payment.paid = True
    payment.paid_at = datetime.utcnow()
    payment.is_gratis = True
    payment.gratis_note = data.get('note') or None
    payment.received_by_id = current_user.id
    # The unpaid charge already debited the balance when it was created (that's
    # what makes it show as owed) -- waiving it forgives that debt the same way
    # collecting cash would, even though no money changes hands. Not doing this
    # left the balance permanently overstating what's actually still owed.
    customer.balance += payment.amount
    db.session.commit()

    # Forgiving a charge is still a deliberate staff decision that settles the
    # debt (the customer isn't required to pay it) -- treated the same as a
    # real payment for purposes of restoring a suspended connection.
    mikrotik_result = _maybe_restore_mikrotik_access(customer)

    return jsonify({
        'message': 'Payment marked gratis — no charge recorded.',
        'payment': _serialize_payment(payment),
        'paid': payment.paid,
        'is_gratis': payment.is_gratis,
        'customer_new_balance': float(customer.balance),
        'mikrotik': mikrotik_result
    })


@app.route('/api/payments/<int:payment_id>/revert', methods=['PUT'])
@jwt_required()
def revert_payment(payment_id):
    """Undo a payment that was mistakenly marked paid (or gratis). Puts it back
    to pending: clears paid/collected state, re-adds the amount to the
    customer's balance if it had been credited, and records who/why for audit."""
    current_username = get_jwt_identity()
    current_user = User.query.filter_by(username=current_username).first()

    roles = [r.strip().lower() for r in current_user.role.split(',')]
    if 'admin' not in roles and 'finance' not in roles:
        return jsonify({'message': 'Unauthorized. Only finance or admin can revert a payment.'}), 403

    payment = tenant_query(Payment).filter_by(id=payment_id).first()
    if not payment:
        return jsonify({'message': 'Payment not found!'}), 404

    if not payment.paid:
        return jsonify({'message': 'Payment is not marked as paid.'}), 400

    if payment.settled_from_credit:
        # No money was collected for this bill -- it was matched to credit the
        # customer already had, and that never moved the balance. Debiting it
        # here (as below) would take the amount off the customer twice.
        return jsonify({'message': "This bill was paid from the customer's own credit, so there is no "
                                   "collection to revert. Delete the bill to cancel the charge and "
                                   "return the credit."}), 400

    closed = _assert_day_open(_payment_flow_day(payment))
    if closed:
        return closed

    data = request.json or {}
    reason = (data.get('reason') or '').strip()
    if not reason:
        return jsonify({'message': 'A reason is required to revert a payment.'}), 400

    customer = tenant_query(Customer).filter_by(id=payment.customer_id).first()
    if not customer:
        return jsonify({'message': 'Customer not found for this payment!'}), 404

    try:
        # Settling a payment -- paid or gratis -- always credits the balance
        # (collecting cash and forgiving the debt both clear what was owed);
        # reverting always debits it back, regardless of which one it was.
        # A refund is the mirror image: issuing it debited the balance, so
        # undoing it credits the amount back.
        withdrawn = _credit_withdrawn_by_removing(payment)
        if payment.is_refund:
            customer.balance += payment.amount
        else:
            customer.balance -= payment.amount

        payment.paid = False
        payment.paid_at = None
        payment.received_by_id = None
        payment.collected = False
        payment.collected_at = None
        payment.collected_by_id = None
        payment.collected_amount = None
        # A staff-set Whish-transfer mark belongs to the collection being
        # undone; gateway ('whish') history is left alone. A refund keeps its
        # channel -- it records how the (now voided) payout was made.
        if payment.collected_via == 'whish_transfer' and not payment.is_refund:
            payment.collected_via = None
            payment.whish_transaction_number = None
        payment.is_gratis = False
        payment.gratis_note = None
        payment.reverted_at = datetime.utcnow()
        payment.reverted_by_id = current_user.id
        payment.revert_reason = reason

        db.session.flush()
        reopen_bills_no_longer_covered_by_credit(customer, withdrawn)
        db.session.commit()

        return jsonify({
            'message': 'Payment reverted to pending.',
            'paid': payment.paid,
            'collected': payment.collected,
            'customer_new_balance': float(customer.balance)
        })
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


def _refund_reason_for(payment_id):
    return f'Refund for payment #{payment_id}'


def _refunded_total(payment):
    """How much of `payment` has already been given back: its refund rows
    still in effect (a reverted refund is paid=False and no longer counts).
    Refund rows carry no foreign key to their original; the server-written
    reason is the link."""
    total = db.session.query(func.coalesce(func.sum(Payment.amount), 0)).filter(
        Payment.tenant_id == payment.tenant_id,
        Payment.customer_id == payment.customer_id,
        Payment.is_refund.is_(True),
        Payment.paid.is_(True),
        Payment.reason == _refund_reason_for(payment.id),
    ).scalar()
    return round(float(total or 0), 4)


@app.route('/api/payments/<int:payment_id>/refund', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@no_double_submit
def refund_payment(payment_id):
    """The ONLY sanctioned path for a negative/refund-style balance
    adjustment. General payment endpoints (add_payment, mark_paid, etc.)
    reject non-positive amounts outright -- a refund is never expressed as a
    negative amount on those. Instead this creates a new, distinct Payment
    row (is_refund=True) recording money paid back to the customer, and
    debits their balance by the refunded amount. Modeled on revert_payment:
    requires admin/finance and a mandatory, non-empty reason for audit."""
    current_username = get_jwt_identity()
    current_user = User.query.filter_by(username=current_username).first()

    payment = tenant_query(Payment).filter_by(id=payment_id).first()
    if not payment:
        return jsonify({'message': 'Payment not found!'}), 404

    if not payment.paid:
        return jsonify({'message': 'Only a paid payment can be refunded.'}), 400
    # Only money that actually came in can go back out.
    if payment.is_refund:
        return jsonify({'message': 'A refund cannot itself be refunded. Revert it instead.'}), 400
    if payment.is_gratis:
        return jsonify({'message': 'A gratis bill cannot be refunded: no money was received for it.'}), 400
    if payment.settled_from_credit:
        return jsonify({'message': "This bill was paid from the customer's credit. "
                                   "Refund the payment that created the credit instead."}), 400

    data = request.json or {}
    reason = (data.get('reason') or '').strip()
    if not reason:
        return jsonify({'message': 'A reason is required to issue a refund.'}), 400

    try:
        refund_amount = _parse_positive_amount(data.get('amount', payment.amount))
    except ValueError as ve:
        return jsonify({'message': str(ve)}), 400

    if refund_amount > payment.amount:
        return jsonify({'message': 'Refund amount cannot exceed the original payment amount.'}), 400
    # ...nor, across several refunds, what is left of it.
    already_refunded = _refunded_total(payment)
    refundable = round(float(payment.amount) - already_refunded, 4)
    if refundable <= _MONEY_EPS:
        return jsonify({'message': 'This payment has already been refunded in full.'}), 400
    if refund_amount > refundable + _MONEY_EPS:
        return jsonify({'message': f'Only {refundable:g} of this payment is left to refund '
                                   f'({already_refunded:g} was already refunded).'}), 400

    closed = _assert_day_open(_tenant_today())  # the refund row is dated now
    if closed:
        return closed

    # How the money went back: cash, or a transfer to the customer's Whish.
    # Defaults to however the original came in. Stored on collected_via like
    # a staff-marked Whish transfer, so the cash flow books it on the right
    # account.
    try:
        paid_via = _paid_via(data, 'whish' if payment.collected_via in _WHISH_VIA else None) or 'cash'
    except ValueError as ve:
        return jsonify({'message': str(ve)}), 400

    customer = tenant_query(Customer).filter_by(id=payment.customer_id).first()
    if not customer:
        return jsonify({'message': 'Customer not found for this payment!'}), 404

    try:
        now = datetime.utcnow()
        refund = new_for_tenant(
            Payment,
            customer_id=customer.id,
            amount=refund_amount,
            # Same currency and locked rate as the money being given back.
            currency=payment.currency,
            fx_rate_to_reporting=payment.fx_rate_to_reporting,
            reason=_refund_reason_for(payment.id),
            date=now,
            paid=True,
            paid_at=now,
            pre_payment=False,
            is_refund=True,
            refund_reason=reason,
            refunded_by_id=current_user.id,
            refunded_at=now,
            collected_via='whish_transfer' if paid_via == 'whish' else None,
        )
        db.session.add(refund)

        # A refund gives money back, reducing what the customer has
        # effectively paid -- the mirror image of a payment being marked
        # paid (which credits the balance).
        customer.balance -= refund_amount

        db.session.flush()
        # Refunding a prepayment takes back credit that may already have paid bills.
        if payment.pre_payment:
            reopen_bills_no_longer_covered_by_credit(customer, refund_amount)
        db.session.commit()

        return jsonify({
            'message': 'Refund issued.',
            'refund_payment_id': refund.id,
            'original_payment_id': payment.id,
            'amount': float(refund_amount),
            'currency': refund.currency,
            'paid_via': paid_via,
            'reason': reason,
            'customer_new_balance': float(customer.balance)
        }), 201
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/payments/bulk_mark_paid', methods=['POST'])
@jwt_required()
@no_double_submit
def bulk_mark_payments_paid():
    """Mark a batch of payments as fully paid in a single request instead of
    one HTTP round trip per row (what the 'select multiple payments' bulk
    action used to do). Mirrors the full-payment branch of mark_payment_as_paid;
    doesn't support the collect/partial-payment options since the bulk UI
    never sends them."""
    current_username = get_jwt_identity()
    current_user = User.query.filter_by(username=current_username).first()
    roles = [r.strip().lower() for r in current_user.role.split(',')]
    if not ('admin' in roles or 'finance' in roles):
        return jsonify({'message': 'Unauthorized to mark payments as fully paid. Only finance or admin can do this.'}), 403

    payment_ids = request.json.get('payment_ids', []) if request.json else []
    if not payment_ids:
        return jsonify({'message': 'payment_ids is required.'}), 400

    payments = tenant_query(Payment).filter(Payment.id.in_(payment_ids)).options(
        db.joinedload(Payment.customer)
    ).all()
    found_ids = {p.id for p in payments}

    # Rows that would get a brand-new "paid now" stamp need today open; rows
    # already collected on an earlier day are allowed late confirms.
    if any(not p.paid and p.collected_at is None for p in payments):
        closed = _assert_day_open(_tenant_today())
        if closed:
            return closed

    succeeded = []
    failed = [{'id': pid, 'error': 'Payment not found'} for pid in payment_ids if pid not in found_ids]
    # A customer with several old unpaid rows settled in one batch only needs
    # one Mikrotik check, not one per row -- the first settled row already
    # re-enables them if they were disabled; re-checking per row is redundant.
    mikrotik_checked_customer_ids = set()

    for payment in payments:
        try:
            customer = payment.customer
            if not customer:
                failed.append({'id': payment.id, 'error': 'Customer not found for this payment'})
                continue
            if payment.is_refund and not payment.paid:
                failed.append({'id': payment.id, 'error': 'A refund cannot be marked paid'})
                continue
            just_settled = not payment.paid
            if just_settled:
                _mark_payment_fully_paid(payment, customer, current_user)
            db.session.commit()
            if just_settled and customer.id not in mikrotik_checked_customer_ids:
                mikrotik_checked_customer_ids.add(customer.id)
                _maybe_restore_mikrotik_access(customer)
            succeeded.append(payment.id)
        except Exception as e:
            db.session.rollback()
            failed.append({'id': payment.id, 'error': str(e)})

    return jsonify({'succeeded': succeeded, 'failed': failed}), 200


@app.route('/api/payments/bulk_delete', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
def bulk_delete_payments():
    """Delete a batch of payments in a single request (see bulk_mark_payments_paid)."""
    payment_ids = request.json.get('payment_ids', []) if request.json else []
    if not payment_ids:
        return jsonify({'message': 'payment_ids is required.'}), 400

    payments = tenant_query(Payment).filter(Payment.id.in_(payment_ids)).options(
        db.joinedload(Payment.customer)
    ).all()
    found_ids = {p.id for p in payments}

    locked_day = _locked_payment_day(payments)
    if locked_day is not None:
        return _assert_day_open(locked_day)

    succeeded = []
    failed = [{'id': pid, 'error': 'Payment not found'} for pid in payment_ids if pid not in found_ids]

    for payment in payments:
        try:
            customer = payment.customer
            if not customer:
                failed.append({'id': payment.id, 'error': 'Customer not found for this payment'})
                continue
            customer.balance += _balance_delta_on_delete(payment)
            _detach_payment_dependents(payment)
            withdrawn = _credit_withdrawn_by_removing(payment)
            db.session.delete(payment)
            db.session.flush()
            reopen_bills_no_longer_covered_by_credit(customer, withdrawn)
            db.session.commit()
            succeeded.append(payment.id)
        except Exception as e:
            db.session.rollback()
            failed.append({'id': payment.id, 'error': str(e)})

    return jsonify({'succeeded': succeeded, 'failed': failed}), 200


@app.route('/api/customers/<int:customer_id>/activate_subscription', methods=['PUT'])
@jwt_required()
@subscription_desk_required()
def activate_subscription(customer_id):
    customer = tenant_query(Customer).filter_by(id=customer_id).first()
    if not customer:
        return jsonify({'message': 'Customer not found!'}), 404

    # Check if the subscription is already active
    if customer.is_subscription_active:
        return jsonify({'message': 'Subscription is already active!'}), 400

    pending_notifications = []
    try:
        subscription_plan = tenant_query(SubscriptionPlan).filter_by(id=customer.subscription_plan_id).first()
        if not subscription_plan:
            return jsonify({'message': 'Subscription plan not found for customer!'}), 404

        now = datetime.utcnow()
        is_expired = not customer.subscription_expiry_date or customer.subscription_expiry_date < now

        customer.is_subscription_active = True

        if is_expired:
            if subscription_plan.billing_cycle == 'monthly':
                new_expiry_date = now + relativedelta(months=1)
            elif subscription_plan.billing_cycle == 'yearly':
                new_expiry_date = now + relativedelta(years=1)
            else:
                new_expiry_date = now + relativedelta(months=1)

            customer.subscription_expiry_date = new_expiry_date

            amount_due = subscription_plan.price - (customer.discount or 0.0)
            if amount_due < 0:
                amount_due = 0.0

            already_billed = (
                has_pending_reseller_charge(customer.id, new_expiry_date, customer.tenant_id) if customer.reseller_id
                else has_pending_payment(customer.id, new_expiry_date, customer.tenant_id)
            )
            if amount_due > 0 and not already_billed:
                if customer.reseller_id:
                    reseller = tenant_query(Reseller).filter_by(id=customer.reseller_id).first()
                    if reseller:
                        reseller.balance += amount_due
                        reseller_payment = ResellerPayment(
                            reseller_id=reseller.id,
                            customer_id=customer.id,
                            amount=amount_due,
                            type='credit_added',
                            date=new_expiry_date,
                            description=f'Reactivation for customer {customer.name}'
                        )
                        db.session.add(reseller_payment)
                else:
                    new_payment = Payment(
                        customer_id=customer.id,
                        amount=amount_due,
                        paid=False,
                        date=now,
                        pre_payment=False
                    )
                    db.session.add(new_payment)
                    _maybe_create_customer_payment_link(new_payment, customer, notify_later=pending_notifications)
                    customer.balance -= amount_due
                    apply_customer_balance_to_unpaid_payments(customer, notify_later=pending_notifications)

        db.session.commit()
        recalculate_estimated_profit(customer.tenant_id)

        expiry_str = customer.subscription_expiry_date.strftime('%Y-%m-%d') if customer.subscription_expiry_date else None
        if expiry_str:
            pending_notifications.append(_customer_whatsapp_sender(
                customer, 'subscription_renewed', {'expiry_date': expiry_str}))
        _dispatch_customer_notifications(pending_notifications)
        return jsonify({
            'message': 'Subscription activated successfully!',
            'subscription_expiry_date': expiry_str
        }), 200
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 400

def _cancel_subscription_core(customer):
    """Mark one customer's subscription inactive. Caller commits and triggers
    recalculate_estimated_profit."""
    customer.is_subscription_active = False


@app.route('/api/customers/<int:customer_id>/cancel_subscription', methods=['PUT'])
@jwt_required()
@subscription_desk_required()
def cancel_subscription(customer_id):
    customer = tenant_query(Customer).filter_by(id=customer_id).first()
    if not customer:
        return jsonify({'message': 'Customer not found!'}), 404

    # Check if the subscription is already canceled
    if not customer.is_subscription_active:
        return jsonify({'message': 'Subscription is already canceled!'}), 400

    try:
        _cancel_subscription_core(customer)

        db.session.commit()
        recalculate_estimated_profit(customer.tenant_id)

        expiry_str = customer.subscription_expiry_date.strftime('%Y-%m-%d') if customer.subscription_expiry_date else None
        return jsonify({
            'message': 'Subscription canceled successfully!',
            'subscription_expiry_date': expiry_str
        }), 200
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 400


@app.route('/api/customers/bulk_cancel_subscription', methods=['POST'])
@jwt_required()
@subscription_desk_required()
def bulk_cancel_subscriptions():
    """Cancel a batch of customer subscriptions in a single request instead of
    one HTTP round trip per row. Recomputes estimated profit once for the
    whole batch rather than once per customer."""
    customer_ids = request.json.get('customer_ids', []) if request.json else []
    if not customer_ids:
        return jsonify({'message': 'customer_ids is required.'}), 400

    customers = tenant_query(Customer).filter(Customer.id.in_(customer_ids)).all()
    found_ids = {c.id for c in customers}

    succeeded = []
    failed = [{'id': cid, 'error': 'Customer not found'} for cid in customer_ids if cid not in found_ids]
    tenant_id = current_tenant_id()

    for customer in customers:
        try:
            if not customer.is_subscription_active:
                failed.append({'id': customer.id, 'error': 'Subscription is already canceled'})
                continue
            _cancel_subscription_core(customer)
            db.session.commit()
            succeeded.append(customer.id)
        except Exception as e:
            db.session.rollback()
            failed.append({'id': customer.id, 'error': str(e)})

    if succeeded:
        recalculate_estimated_profit(tenant_id)

    return jsonify({'succeeded': succeeded, 'failed': failed}), 200



# --- NEW ENDPOINT FOR UNPAID STATEMENT ---
@app.route('/api/customers/<int:customer_id>/unpaid_receipt', methods=['GET'])
@jwt_required()
def get_unpaid_receipt(customer_id):
    """
    Generates a combined statement for all of a customer's unpaid payments.
    """
    try:
        customer = tenant_query(Customer).filter_by(id=customer_id).first()
        if not customer:
            return jsonify({'message': 'Customer not found!'}), 404

        # Find all unpaid payments for this customer
        unpaid_payments = tenant_query(Payment).filter_by(
            customer_id=customer_id,
            paid=False
        ).order_by(Payment.date.asc()).all()

        if not unpaid_payments:
            return jsonify({'message': 'No unpaid payments found for this customer.'}), 404

        # Prepare the list of unpaid items
        unpaid_items = []
        total_unpaid_balance = 0
        for payment in unpaid_payments:
            # Try to determine the description for the payment
            description = "Subscription Fee"  # Default description
            if payment.addon_purchases:
                description = payment.addon_purchases[0].description
            
            unpaid_items.append({
                'date': payment.date.strftime('%Y-%m-%d'),
                'description': description,
                'amount': float(payment.amount)
            })
            total_unpaid_balance += payment.amount

        # Fetch business settings
        business_settings = tenant_query(BusinessSettings).first()
        business_info = {
            'business_name': business_settings.business_name if business_settings else "Your Business",
            'business_address': business_settings.address if business_settings else "",
            'business_mobile': business_settings.mobile if business_settings else "",
            'business_email': business_settings.email if business_settings else "",
            'business_website': business_settings.website if business_settings else "",
            'business_logo_url': storage.url(business_settings.logo_url) if business_settings and business_settings.logo_url else DEFAULT_LOGO_URL
        }

        # Prepare the final receipt data
        receipt_data = {
            'customer_name': customer.name,
            'customer_phone': customer.phone,
            'customer_address': customer.address,
            'statement_date': datetime.utcnow().strftime('%Y-%m-%d'),
            'unpaid_items': unpaid_items,
            'total_unpaid_balance': float(total_unpaid_balance),
            'customer_current_balance': float(customer.balance), # The overall account balance
            **business_info
        }

        return jsonify(receipt_data), 200

    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

@app.route('/api/customers/<int:customer_id>/balance', methods=['GET'])
@jwt_required()
def get_customer_balance(customer_id):
    customer = tenant_query(Customer).filter_by(id=customer_id).first()
    if not customer:
        return jsonify({'message': 'Customer not found!'}), 404

    # Recalculate based on current state (though customer.balance should be real-time)
    # Ensure this logic matches how balance is updated on POST/PUT
    unpaid_payments = tenant_query(Payment).filter_by(customer_id=customer_id, paid=False, pre_payment=False).all()
    # A positive unpaid_balance means the customer owes this amount
    calculated_unpaid_balance = sum(p.amount for p in unpaid_payments)

    pre_payments = tenant_query(Payment).filter_by(customer_id=customer_id, paid=True, pre_payment=True).all()
    # A positive pre-payment_balance means the customer has paid in advance
    calculated_pre_payment_balance = sum(p.amount for p in pre_payments)

    # Net balance: positive for credit, negative for amount owed
    calculated_total_balance = calculated_pre_payment_balance - calculated_unpaid_balance

    return jsonify({
        'stored_balance': float(customer.balance), # Show the stored balance for comparison
        'calculated_unpaid_balance': calculated_unpaid_balance,
        'calculated_pre_payment_balance': calculated_pre_payment_balance,
        'calculated_total_balance': calculated_total_balance
    })
    
    
@app.route('/api/receipt/<int:payment_id>', methods=['GET'])
@jwt_required()
def get_receipt(payment_id):
    payment = tenant_query(Payment).filter_by(id=payment_id).first()
    if not payment:
        return jsonify({'message': 'Payment not found!'}), 404

    customer = tenant_query(Customer).filter_by(id=payment.customer_id).first()
    if not customer:
        return jsonify({'message': 'Customer not found for this payment!'}), 404

    subscription_plan = None
    # Attempt to find the subscription plan if this isn't a pre-payment and not explicitly an addon
    if not payment.pre_payment:
        # Assuming that regular payments are associated with the customer's current subscription plan
        subscription_plan = tenant_query(SubscriptionPlan).filter_by(id=customer.subscription_plan_id).first()


    subscription_start_day = customer.subscription_start_date.day
    try:
        # Use the same day as subscription start, but in the payment month/year
        receipt_date = datetime(payment.date.year, payment.date.month, subscription_start_day)
    except ValueError:
        # If the day doesn't exist in this month (e.g., 31st in February)
        # Use the last day of the month
        import calendar
        last_day = calendar.monthrange(payment.date.year, payment.date.month)[1]
        receipt_date = datetime(payment.date.year, payment.date.month, min(subscription_start_day, last_day))

    # Prepare receipt data
    receipt_data = {
        'payment_id': payment.id,
        'customer_name': customer.name,
        'customer_phone': customer.phone,
        'customer_address': customer.address,
        'payment_date': receipt_date.strftime('%Y-%m-%d'),
        'subscription_start_date': customer.subscription_start_date.strftime('%Y-%m-%d'),
        'amount_on_record': float(payment.amount), # This is the *remaining* amount on the payment record
        'paid_status': 'Paid' if payment.paid else 'Pending',
        'payment_type': 'Subscription Payment' if not payment.pre_payment and not payment.addon_purchases else 'Additional Payment (Pre-Payment)' if payment.pre_payment else 'Addon Purchase',
        'subscription_plan_details': {
            'name': subscription_plan.name if subscription_plan else None,
            'price': float(subscription_plan.price) if subscription_plan else None,
            'billing_cycle': subscription_plan.billing_cycle if subscription_plan else None
        },
        'addon_description': payment.addon_purchases[0].description if payment.addon_purchases else None,
        'business_name': '', # To be fetched from BusinessSettings
        'business_address': '', # To be fetched from BusinessSettings
        'business_mobile': '', # To be fetched from BusinessSettings
        'business_email': '', # To be fetched from BusinessSettings
        'business_website': '', # To be fetched from BusinessSettings
        'business_logo_url': DEFAULT_LOGO_URL # To be fetched from BusinessSettings
    }

    # Fetch business settings for the receipt
    business_settings = tenant_query(BusinessSettings).first()
    if business_settings:
        receipt_data['business_name'] = business_settings.business_name
        receipt_data['business_address'] = business_settings.address
        receipt_data['business_mobile'] = business_settings.mobile
        receipt_data['business_email'] = business_settings.email
        receipt_data['business_website'] = business_settings.website
        receipt_data['business_logo_url'] = storage.url(business_settings.logo_url) if business_settings.logo_url else DEFAULT_LOGO_URL


    return jsonify(receipt_data)


@app.route('/api/receipts/with-current-balance', methods=['GET'])
@jwt_required()
def get_receipts_with_current_balance():
    search_query = request.args.get('search_query', '')
    query = tenant_query(GeneratedReceipt).join(Customer).options(
        db.contains_eager(GeneratedReceipt.customer)
    ).order_by(GeneratedReceipt.billing_date.desc())

    if search_query:
        query = query.filter(Customer.name.ilike(f'%{search_query}%'))

    receipts = query.all()

    result = []
    for r in receipts:
        receipt_data = json.loads(r.receipt_data)

        # Get the current balance for this customer
        current_balance = float(r.customer.balance) if r.customer else 0.0
        
        # Update the balance in the receipt data
        receipt_data['customer_current_balance'] = current_balance
        receipt_data['balance_updated'] = True  # Flag to indicate balance was updated
        
        result.append({
            'id': r.id,
            'receipt_number': r.receipt_number,
            'customer_id': r.customer_id,
            'customer_name': r.customer.name,
            'billing_date': r.billing_date.strftime('%Y-%m-%d'),
            'generation_date': r.generation_date.strftime('%Y-%m-%d %H:%M'),
            'print_count': r.print_count,
            'last_printed_date': r.last_printed_date.strftime('%Y-%m-%d %H:%M') if r.last_printed_date else 'Never',
            'receipt_data': receipt_data
        })
    
    return jsonify(result)


@app.route('/api/receipts/<int:receipt_id>', methods=['DELETE'])
@jwt_required()
def delete_receipt(receipt_id):
    try:
        receipt = tenant_query(GeneratedReceipt).filter_by(id=receipt_id).first()
        if not receipt:
            return jsonify({'message': 'Receipt not found!'}), 404
        # Numbered slips are kept: deleting one would let it be regenerated
        # with different figures under a new number.
        return jsonify({'error': 'Receipts are numbered and kept. A receipt goes away only with its bill.',
                        'message': 'Receipts are numbered and kept. A receipt goes away only with its bill.'}), 409
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

def _ledger_total_by_month(model, entry_type, start_day=None, end_day=None):
    """{'YYYY-MM': total} of one kind of ResellerPayment / UpstreamProviderPayment
    row for the current tenant, optionally between two business-local days
    (inclusive). Months are on the business calendar, like customer income."""
    q = db.session.query(model.date, model.amount).filter(
        model.tenant_id == current_tenant_id(), model.type == entry_type)
    since, until = _instant_bounds(start_day, end_day)
    if since is not None:
        q = q.filter(model.date >= since)
    if until is not None:
        q = q.filter(model.date < until)
    out = {}
    for when, amount in q:
        month = _local_month(when)
        out[month] = out.get(month, 0.0) + float(amount or 0)
    return out


def _reseller_income_by_month(start=None, end=None):
    """Money resellers actually paid in. A reseller's customers are billed to
    the reseller's account, not as customer payments, so this is the only place
    that income shows up; like customer income it counts when it is received."""
    return _ledger_total_by_month(ResellerPayment, 'payment_received', start, end)


def _upstream_cost_by_month(start=None, end=None):
    """Money paid out to upstream providers (balance top-ups) -- the cost of
    the service being resold. Counted when paid, like every other expense."""
    return _ledger_total_by_month(UpstreamProviderPayment, 'balance_topup', start, end)


@app.route('/api/reports/expenses-total', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_expenses_total():
    # Direct cash expenses (exclude credit purchases). A payroll payment is
    # identified by employee_id being set -- not by category name -- so this
    # still works correctly even if the Payroll category gets renamed.
    exp_data = {item.month: item.total_expenses for item in db.session.query(
        month_key(Expense.date).label('month'),
        func.sum(Expense.amount).label('total_expenses')
    ).filter(Expense.tenant_id == current_tenant_id(), Expense.is_credit == False,
              Expense.employee_id.is_(None)).group_by('month').all()}

    payroll_exp_data = {item.month: item.total for item in db.session.query(
        month_key(Expense.date).label('month'),
        func.sum(Expense.amount).label('total')
    ).filter(Expense.tenant_id == current_tenant_id(), Expense.is_credit == False,
              Expense.employee_id.isnot(None)).group_by('month').all()}

    # Supplier cash payments
    sp_data = {item.month: item.total_sp for item in db.session.query(
        month_key(SupplierPayment.payment_date).label('month'),
        func.sum(SupplierPayment.amount).label('total_sp')
    ).filter(SupplierPayment.tenant_id == current_tenant_id()).group_by('month').all()}

    # Legacy salary payments predating the move to Expense-based payroll (see
    # record_employee_payment) -- still counted so historical totals don't drop.
    sal_data = {item.month: item.total_sal for item in db.session.query(
        month_key(SalaryPayment.payment_date).label('month'),
        func.sum(SalaryPayment.amount).label('total_sal')
    ).filter(SalaryPayment.tenant_id == current_tenant_id()).group_by('month').all()}

    upstream_data = _upstream_cost_by_month()

    all_months = sorted(set(exp_data.keys()) | set(payroll_exp_data.keys()) | set(sp_data.keys())
                        | set(sal_data.keys()) | set(upstream_data.keys()))

    return jsonify([{
        'month': m,
        'value': float(exp_data.get(m, 0.0) or 0.0) + float(payroll_exp_data.get(m, 0.0) or 0.0)
                 + float(sp_data.get(m, 0.0) or 0.0) + float(sal_data.get(m, 0.0) or 0.0)
                 + upstream_data.get(m, 0.0),
        # Breakdown of the same total by source -- computed above either way,
        # previously discarded once summed into `value`.
        'manual': float(exp_data.get(m, 0.0) or 0.0),
        'supplier': float(sp_data.get(m, 0.0) or 0.0),
        'payroll': float(payroll_exp_data.get(m, 0.0) or 0.0) + float(sal_data.get(m, 0.0) or 0.0),
        'upstream': upstream_data.get(m, 0.0),
    } for m in all_months])


@app.route('/api/reports/monthly-revenue', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_monthly_revenue():
    # Customer income -- the one shared definition (see _customer_income_by_month).
    sales_data = _customer_income_by_month()

    # Get expenses (exclude credit purchases)
    expenses_query = db.session.query(
        month_key(Expense.date).label('month'),
        func.sum(Expense.amount).label('total_expenses')
    ).filter(Expense.tenant_id == current_tenant_id(), Expense.is_credit == False).group_by('month').all()

    # Get supplier cash payments
    sp_query = db.session.query(
        month_key(SupplierPayment.payment_date).label('month'),
        func.sum(SupplierPayment.amount).label('total_sp')
    ).filter(SupplierPayment.tenant_id == current_tenant_id()).group_by('month').all()

    # Get salary cash payments
    sal_query = db.session.query(
        month_key(SalaryPayment.payment_date).label('month'),
        func.sum(SalaryPayment.amount).label('total_sal')
    ).filter(SalaryPayment.tenant_id == current_tenant_id()).group_by('month').all()

    expenses_data = {item.month: (item.total_expenses or 0.0) for item in expenses_query}
    sp_data = {item.month: (item.total_sp or 0.0) for item in sp_query}
    sal_data = {item.month: (item.total_sal or 0.0) for item in sal_query}
    reseller_data = _reseller_income_by_month()
    upstream_data = _upstream_cost_by_month()

    # Merge months
    all_months = sorted(set(sales_data.keys()) | set(expenses_data.keys()) | set(sp_data.keys())
                        | set(sal_data.keys()) | set(reseller_data.keys()) | set(upstream_data.keys()))

    result = []
    for month in all_months:
        sales = float(sales_data.get(month, 0.0) or 0.0) + reseller_data.get(month, 0.0)
        expenses = (float(expenses_data.get(month, 0.0) or 0.0) + float(sp_data.get(month, 0.0) or 0.0)
                    + float(sal_data.get(month, 0.0) or 0.0) + upstream_data.get(month, 0.0))
        result.append({
            'month': month,
            'value': float(sales - expenses)
        })

    return jsonify(result)

def _public_base_url(tenant_id=None):
    """Base URL for customer-facing links. On-prem installs use the tenant's
    configured BusinessSettings.public_url (first tenant when tenant_id is
    None); everything else falls back to Config.APP_BASE_URL."""
    if onprem.is_onprem():
        q = BusinessSettings.query
        if tenant_id is not None:
            q = q.filter_by(tenant_id=tenant_id)
        else:
            q = q.order_by(BusinessSettings.tenant_id, BusinessSettings.id)
        bs = q.first()
        if bs and bs.public_url:
            return bs.public_url
    return Config.APP_BASE_URL


def _whish_base_url_kwargs(tenant_id):
    """Extra create_payment kwargs: only override the callback base URL when
    it differs from the default, so SaaS behaviour is byte-for-byte unchanged."""
    base = _public_base_url(tenant_id)
    return {} if base == Config.APP_BASE_URL else {'base_url': base}


@app.route('/api/business-settings', methods=['POST'])
@jwt_required()
def save_business_settings():
    try:
        if 'reporting_currency' in request.form:
            _requested_reporting_currency = request.form.get('reporting_currency')
            if not Currency.query.filter_by(code=_requested_reporting_currency, active=True).first():
                return jsonify({'error': f"Unknown or inactive currency code '{_requested_reporting_currency}'."}), 400

        if 'network_access_mode' in request.form:
            # The column just accepts any string up to 10 chars; anything
            # other than 'agent' silently reads back as direct mode (see
            # _tenant_access_mode's `or 'direct'` fallback), which makes a
            # typo here a silent no-op instead of a visible error.
            _requested_network_access_mode = request.form.get('network_access_mode')
            if _requested_network_access_mode not in ('direct', 'agent'):
                return jsonify({'error': f"Invalid network_access_mode "
                                         f"'{_requested_network_access_mode}'. "
                                         f"Must be 'direct' or 'agent'."}), 400

        if 'timezone' in request.form:
            _requested_tz = (request.form.get('timezone') or '').strip()
            try:
                ZoneInfo(_requested_tz)
            except (ZoneInfoNotFoundError, ValueError, OSError):
                return jsonify({'error': f"Unknown timezone '{_requested_tz}'. Use an IANA name like 'Asia/Beirut'."}), 400
            _current_settings = tenant_query(BusinessSettings).first()
            _current_tz = (_current_settings.timezone if _current_settings else None) or DEFAULT_TIMEZONE
            if _requested_tz != _current_tz and _latest_close_day() is not None:
                _msg = 'Reopen all closed days to change the time zone.'
                return jsonify({'error': _msg, 'message': _msg, 'code': 'timezone_locked'}), 409

        _public_url_provided = 'public_url' in request.form
        _public_url_value = None
        if _public_url_provided:
            _public_url_value = (request.form.get('public_url') or '').strip().rstrip('/') or None
            if _public_url_value and not _public_url_value.startswith(('https://', 'http://')):
                return jsonify({'error': "public_url must start with https:// or http://"}), 400

        # Fetch existing settings or create new
        settings = tenant_query(BusinessSettings).first()
        if not settings:
            settings = BusinessSettings(
                business_name=request.form.get('business_name', "Default Business"),
                address=request.form.get('address', ""),
                mobile=request.form.get('mobile', ""),
                email=request.form.get('email', ""),
                website=request.form.get('website', ""),
                network_mode=request.form.get('network_mode', "none"),
                network_access_mode=request.form.get('network_access_mode', 'direct'),
                upstream_sync_automation_enabled=_parse_bool_form_field(
                    request.form.get('upstream_sync_automation_enabled'), default=False),
                multi_currency_enabled=_parse_bool_form_field(
                    request.form.get('multi_currency_enabled'), default=False),
                reporting_currency=request.form.get('reporting_currency', 'USD'),
            )
            db.session.add(settings)

        # Handle file upload for logo
        logo_url = None
        if 'logo' in request.files:
            file = request.files['logo']
            if file and allowed_file(file.filename):
                logo_url = storage.save(file, current_tenant_id())  # tenant-namespaced key

        # Update fields from form data
        settings.business_name = request.form.get('business_name', settings.business_name)
        settings.address = request.form.get('address', settings.address)
        settings.mobile = request.form.get('mobile', settings.mobile)
        settings.email = request.form.get('email', settings.email)
        settings.website = request.form.get('website', settings.website)
        if _public_url_provided:
            settings.public_url = _public_url_value
        settings.network_mode = request.form.get('network_mode', settings.network_mode)
        settings.network_access_mode = request.form.get(
            'network_access_mode', settings.network_access_mode)
        if 'upstream_sync_automation_enabled' in request.form:
            settings.upstream_sync_automation_enabled = _parse_bool_form_field(
                request.form.get('upstream_sync_automation_enabled'), default=settings.upstream_sync_automation_enabled)
        if 'multi_currency_enabled' in request.form:
            settings.multi_currency_enabled = _parse_bool_form_field(
                request.form.get('multi_currency_enabled'), default=settings.multi_currency_enabled)
        if 'reporting_currency' in request.form:
            # Already validated above (before the create/update branch).
            settings.reporting_currency = request.form.get('reporting_currency')
        if 'timezone' in request.form:
            # Validated above.
            settings.timezone = request.form.get('timezone').strip()

        # Only update logo_url if a new file was uploaded
        if logo_url:
            settings.logo_url = logo_url 

        db.session.commit()
        return jsonify({'message': 'Business settings saved successfully!', 'settings': settings.to_dict()}), 200

    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 400

        
@app.route('/api/business-settings', methods=['GET'])
@jwt_required()
def get_business_settings():
    settings = tenant_query(BusinessSettings).first()
    if settings:
        return jsonify({'settings': settings.to_dict()}), 200
    else:
        # Return default settings instead of a 404 error
        return jsonify({
            'settings': {
                'logo_url': DEFAULT_LOGO_URL,
                'business_name': "Default Business",
                'address': "",
                'mobile': "",
                'email': "",
                'website': "",
                'network_mode': "none",
                'network_access_mode': "direct",
                'upstream_sync_automation_enabled': False,
                'multi_currency_enabled': False,
                'reporting_currency': 'USD',
                'timezone': DEFAULT_TIMEZONE
            }
        }), 200


@app.route('/api/exchange-rates', methods=['POST'])
@jwt_required()
@admin_required()
def create_exchange_rate():
    """Manual FX-rate entry (see
    docs/superpowers/specs/2026-08-27-multi-currency-accounting-design.md).
    Rejected outright when multi_currency_enabled is off -- no point letting a
    tenant populate a table their own payment flow will never consult."""
    settings = tenant_query(BusinessSettings).first()
    if not settings or not settings.multi_currency_enabled:
        return jsonify({'error': 'Multi-currency accounting is not enabled for this business.'}), 400

    data = request.json or {}
    from_currency = data.get('from_currency')
    to_currency = data.get('to_currency')
    if not Currency.query.filter_by(code=from_currency, active=True).first():
        return jsonify({'error': f"Unknown or inactive currency code '{from_currency}'."}), 400
    if not Currency.query.filter_by(code=to_currency, active=True).first():
        return jsonify({'error': f"Unknown or inactive currency code '{to_currency}'."}), 400
    try:
        rate = float(data.get('rate'))
    except (TypeError, ValueError):
        return jsonify({'error': 'rate must be a valid number.'}), 400
    if not math.isfinite(rate) or rate <= 0:
        return jsonify({'error': 'rate must be greater than zero.'}), 400

    effective_at = datetime.utcnow()
    if data.get('effective_at'):
        try:
            effective_at = datetime.fromisoformat(data['effective_at'].replace('Z', '+00:00')).replace(tzinfo=None)
        except ValueError:
            return jsonify({'error': 'effective_at must be a valid ISO-8601 datetime.'}), 400

    current_username = get_jwt_identity()
    current_user = User.query.filter_by(username=current_username).first()
    row = new_for_tenant(
        ExchangeRate, from_currency=from_currency, to_currency=to_currency, rate=rate,
        effective_at=effective_at, created_by_id=current_user.id if current_user else None,
    )
    db.session.add(row)
    db.session.commit()
    return jsonify({'message': 'Exchange rate added.', 'exchange_rate': row.to_dict()}), 201


@app.route('/api/exchange-rates', methods=['GET'])
@jwt_required()
def list_exchange_rates():
    rows = tenant_query(ExchangeRate).order_by(ExchangeRate.effective_at.desc()).all()
    return jsonify({'exchange_rates': [r.to_dict() for r in rows]}), 200


@app.route('/api/whatsapp-settings', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
@require_module('whatsapp')
def get_whatsapp_settings():
    settings = tenant_query(WhatsAppSettings).first()
    webhook_url = _public_base_url(current_tenant_id()) + "/api/whatsapp/webhook"
    if settings:
        return jsonify({'settings': settings.to_dict(), 'webhook_url': webhook_url,
                        'connection': settings.connection_view()}), 200
    # Return safe defaults if not configured yet
    return jsonify({'webhook_url': webhook_url,
                    'connection': WhatsAppSettings(connection_method='manual',
                                                   connection_status='disconnected').connection_view(),
                    'settings': {
        'mode': 'deeplink', 'enabled': False,
        'phone_number_id': '', 'business_account_id': '', 'app_id': '',
        'app_secret': '', 'access_token': '', 'api_version': 'v19.0',
        'template_payment_paid': 'payment_confirmation',
        'template_subscription_created': 'subscription_created',
        'template_subscription_renewed': 'subscription_renewal',
        'template_payment_reminder': 'payment_reminder',
        'template_current_balance': 'current_balance',
        'template_forward_alert': 'customer_reply_alert',
        'template_bulk_outage': 'outage_alert',
        'template_bulk_maintenance': 'maintenance_alert',
        'template_bulk_feature': 'feature_update',
        'template_bulk_offer': 'special_offer',
        'template_payment_link': 'payment_link',
        'template_reseller_credit_added': 'reseller_credit_added',
        'template_reseller_discount_applied': 'reseller_discount_applied',
        'template_reseller_customer_renewed': 'reseller_customer_renewed',
        'template_reseller_payment_collected': 'reseller_payment_collected',
        'template_language': 'en',
        'deeplink_msg_payment': 'Dear {customer_name}, your payment of ${amount} has been received. Thank you!',
        'deeplink_msg_renewal': 'Dear {customer_name}, your subscription has been renewed until {expiry_date}. Thank you!',
        'deeplink_msg_payment_link': 'Hi {customer_name}, here is your payment link: {pay_url}',
        'deeplink_msg_payment_reminder': 'Dear {customer_name}, this is a friendly reminder that your subscription payment is due. Balance: ${balance}. Thank you!',
        'deeplink_msg_current_balance': 'Dear {customer_name}, your current balance is ${balance}. Expiry date: {expiry_date}. Thank you!',
        'forwarding_mobile': '', 'webhook_verify_token': 'delta_net_whatsapp_secret',
        'auto_reply_enabled': True,
        'auto_reply_message': "your message will be redirected to customer services team, they will respond in minutes, thank you.\n\nسيتم تحويل رسالتك الى قسم خدمة الزبائن, يقومون بالرد خلال دقائق, شكرا لكم",
        'template_forward_keepalive': 'daily_checkin',
        'last_forwarding_keepalive_sent_at': None,
    }}), 200

@app.route('/api/whatsapp-settings/deeplink', methods=['GET'])
@jwt_required()
def get_whatsapp_deeplink_settings():
    """The slice of WhatsApp settings a front-desk role needs to open a wa.me
    deep link after collecting a payment or renewing: on/off, mode and the
    message texts. GET /api/whatsapp-settings stays admin/finance because it
    returns the Meta access token and app secret -- a cashier or collector
    calling it got a 403 the page swallowed, so it treated WhatsApp as off and
    never opened the link."""
    if not any(r in ('admin', 'finance', 'cashier', 'collector') for r in _jwt_roles()):
        return jsonify(msg="Not authorized"), 403
    settings = tenant_query(WhatsAppSettings).first()
    full = settings.to_dict() if settings else {}
    # Core payment screens call this to build a wa.me link, so it is never
    # gated (403): with the whatsapp module off it reports "not configured".
    _wa_on = modules.is_enabled(current_tenant(), 'whatsapp')
    # The business's own details are filled in here, the customer's in the browser.
    text = lambda field, default: wa_messages.fill_business(
        sys.modules[__name__], current_tenant_id(), full.get(field) or default)
    return jsonify({'settings': {
        'enabled': bool(full.get('enabled', False)) and _wa_on,
        'mode': full.get('mode') or 'deeplink',
        'deeplink_msg_payment': text('deeplink_msg_payment', 'Dear {customer_name}, your payment of ${amount} has been received. Thank you!'),
        'deeplink_msg_renewal': text('deeplink_msg_renewal', 'Dear {customer_name}, your subscription has been renewed until {expiry_date}. Thank you!'),
        'deeplink_msg_payment_link': text('deeplink_msg_payment_link', 'Hi {customer_name}, here is your payment link: {pay_url}'),
        'deeplink_msg_payment_reminder': text('deeplink_msg_payment_reminder', 'Dear {customer_name}, this is a friendly reminder that your subscription payment is due. Balance: ${balance}. Thank you!'),
        'deeplink_msg_current_balance': text('deeplink_msg_current_balance', 'Dear {customer_name}, your current balance is ${balance}. Expiry date: {expiry_date}. Thank you!'),
    }}), 200

_WA_CREDENTIAL_FIELDS = ('phone_number_id', 'business_account_id', 'app_id', 'app_secret',
                         'access_token', 'api_version', 'webhook_verify_token')


@app.route('/api/whatsapp-settings', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('whatsapp')
def save_whatsapp_settings():
    data = request.json
    try:
        # Plan-gating: WhatsApp Cloud API (auto-send) mode requires a plan that allows it.
        if data.get('mode') == 'api' and not plans.limits(current_tenant().plan)["whatsapp_api"]:
            return jsonify({"msg": "WhatsApp API mode requires an upgraded plan."}), 402
        settings = tenant_query(WhatsAppSettings).first()
        if not settings:
            settings = new_for_tenant(WhatsAppSettings)
            db.session.add(settings)
        fields = ['mode','enabled','phone_number_id','business_account_id','app_id',
                  'app_secret','access_token','api_version','template_payment_paid',
                  'template_subscription_created', 'template_subscription_renewed','template_payment_reminder', 'template_current_balance',
                  'template_forward_alert', 'template_bulk_outage', 'template_bulk_maintenance', 'template_bulk_feature', 'template_bulk_offer',
                  'template_payment_link',
                  'template_reseller_credit_added', 'template_reseller_discount_applied',
                  'template_reseller_customer_renewed', 'template_reseller_payment_collected',
                  'template_language','deeplink_msg_payment','deeplink_msg_renewal', 'deeplink_msg_payment_link',
                  'deeplink_msg_payment_reminder', 'deeplink_msg_current_balance',
                  'forwarding_mobile', 'webhook_verify_token', 'auto_reply_enabled', 'auto_reply_message',
                  'template_forward_keepalive']
        automatic = wa_connect.is_automatic(settings)
        if automatic:
            # Credentials of an Embedded Signup connection come only from the
            # connect flow; the form must not overwrite them (GET blanks them).
            fields = [f for f in fields if f not in _WA_CREDENTIAL_FIELDS]
        for key, entry in wa_standard_templates.CATALOG.items():
            # Picking another template by hand overrides a wording still in review.
            f = entry['settings_field']
            if settings.id and f in data and data[f] != wa_messages.active_name(settings, key):
                wa_messages.drop_candidates(sys.modules[__name__], settings.tenant_id, key)
        for f in fields:
            if f in data:
                setattr(settings, f, data[f])
        if not automatic:
            settings.connection_method = 'manual'
            settings.connection_status = ('connected' if settings.access_token and settings.phone_number_id
                                          else 'disconnected')
            settings.status_reason = None
        settings.updated_at = datetime.utcnow()
        db.session.commit()

        # Automatically subscribe app to WABA webhooks via Graph API
        if not automatic and settings.access_token and settings.business_account_id:
            try:
                api_ver = settings.api_version or 'v19.0'
                sub_url = f"https://graph.facebook.com/{api_ver}/{settings.business_account_id}/subscribed_apps"
                sub_headers = {'Authorization': f"Bearer {settings.access_token}"}
                requests.post(sub_url, headers=sub_headers, timeout=5)
            except Exception as ex_sub:
                logging.warning(f"Could not auto-subscribe app to WABA: {ex_sub}")

        return jsonify({'message': 'WhatsApp settings saved!', 'settings': settings.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

@app.route('/api/tenant-whish-settings', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
@require_module('whish_payments')
def get_tenant_whish_settings():
    settings = tenant_query(TenantWhishSettings).first()
    if settings:
        return jsonify({'settings': settings.to_dict()}), 200
    return jsonify({'settings': {
        'enabled': False, 'whish_channel': '', 'whish_secret': '',
        'display_name_override': '', 'configured': False,
    }}), 200


@app.route('/api/tenant-whish-settings', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('whish_payments')
def save_tenant_whish_settings():
    data = request.json or {}
    tenant = current_tenant()
    try:
        settings = tenant_query(TenantWhishSettings).first()
        if not settings:
            settings = TenantWhishSettings()
            db.session.add(settings)
        for f in ('whish_channel', 'whish_secret', 'display_name_override'):
            if f in data:
                setattr(settings, f, data[f])
        # 'enabled' only meaningfully flips true once both credentials are
        # actually present -- server-side, not trusting the client's flag --
        # matching the spec's Data model note ("enabled only flips to
        # meaningfully-true once both credential fields are populated").
        requested_enabled = bool(data.get('enabled'))
        settings.enabled = requested_enabled and bool(settings.whish_channel) and bool(settings.whish_secret)
        settings.updated_at = datetime.utcnow()
        db.session.commit()
        return jsonify({'message': 'Whish settings saved!', 'settings': settings.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/tenant/whish/public-pay-link', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
@require_module('whish_payments')
def get_public_pay_link():
    """Staff-facing: the tenant-wide self-service Whish payment page's
    current link, if one has been generated yet (Task 20). slug is None
    until the frontend lazily generates it on first load of the settings
    card, or a reviewer chooses to build a "generate" step in explicitly."""
    tenant = current_tenant()
    slug = tenant.public_pay_slug
    return jsonify({
        'slug': slug,
        'url': f"{_public_base_url(tenant.id)}/pay-business?slug={slug}" if slug else None,
    }), 200


@app.route('/api/tenant/whish/public-pay-link/regenerate', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('whish_payments')
def regenerate_public_pay_link():
    """Staff-facing: (re)generate the tenant-wide self-service Whish payment
    page's slug (Task 20). Same Pro-plan gate as Task 3's settings save --
    this whole feature is Pro-only. Regenerating deliberately invalidates
    the old link (a new random slug replaces it) -- unlike a one-time
    secret, this link is meant to be long-lived and handed out broadly, so
    regeneration is a deliberate "burn the old one" action (e.g. if it
    leaked somewhere unwanted), not something to do casually. The frontend
    must warn staff of that before calling this."""
    tenant = current_tenant()
    tenant.public_pay_slug = secrets.token_urlsafe(12)
    db.session.commit()
    return jsonify({
        'slug': tenant.public_pay_slug,
        'url': f"{_public_base_url(tenant.id)}/pay-business?slug={tenant.public_pay_slug}",
    }), 200


@app.route('/api/pay/t/<slug>', methods=['GET'])
@limiter.limit("60 per minute")
def public_tenant_pay_branding(slug):
    """Public: branding for the tenant-wide self-service Whish payment page
    (2026-08-27 plan amendment). Logo only -- no brand color, per the
    amendment's explicit decision (no such field exists in this codebase,
    and it was decided not to add one). Low-risk info (name/logo, nothing
    customer-specific) so the limit here is generous compared to the lookup
    route below."""
    tenant = Tenant.query.filter_by(public_pay_slug=slug).first()
    if not tenant or not modules.is_enabled(tenant, 'whish_payments'):
        return jsonify({"error": "not found"}), 404
    bs = BusinessSettings.query.filter_by(tenant_id=tenant.id).first()
    return jsonify({
        "business_name": bs.business_name if bs else tenant.name,
        "logo_url": bs.to_dict()['logo_url'] if bs else DEFAULT_LOGO_URL,
    })


@app.route('/api/pay/t/<slug>/lookup', methods=['POST'])
@limiter.limit("10 per minute")
@limiter.limit("50 per hour", key_func=lambda: request.view_args.get("slug", ""))
def public_tenant_pay_lookup(slug):
    """Public: phone -> name lookup so the customer can confirm they're
    paying against the right subscription before entering an amount. Two
    stacked limits: per-IP (10/min, catches a single attacker) and
    per-tenant-slug (50/hr across all IPs, catches distributed enumeration
    against one tenant's customer list) -- there is no existing lockout
    precedent in this codebase to reuse (see the plan amendment's
    investigation), so both are new. Returns every phone match rather than
    guessing which one the customer means -- Customer.phone has no
    uniqueness constraint (e.g. a household sharing one number across two
    family members' subscriptions); see Task 17's Judgment call."""
    tenant = Tenant.query.filter_by(public_pay_slug=slug).first()
    if not tenant or not modules.is_enabled(tenant, 'whish_payments'):
        return jsonify({"error": "not found"}), 404

    phone = (request.get_json(silent=True) or {}).get('phone', '').strip()
    if not phone:
        return jsonify({"error": "phone required"}), 400

    # Explicit tenant_id filter, not tenant_query -- this is a public route
    # with no request-context tenant, same convention as Tasks 7-9's routes.
    matches = Customer.query.filter_by(tenant_id=tenant.id, phone=phone).all()

    if not matches:
        return jsonify({"error": "not found"}), 404

    return jsonify({"customers": [{"customer_id": c.id, "name": c.name} for c in matches]})


def _apply_whish_debt_then_prepayment(customer, attempt):
    """Applies a successful self-service Whish payment: pays down the
    customer's oldest unpaid, non-prepayment Payment rows in full (never
    partial -- mirrors apply_customer_balance_to_unpaid_payments's existing
    all-or-nothing-per-row behavior, app.py's Payment.date.asc() ordering),
    then records any remainder as a new pre_payment=True Payment row,
    matching the existing manual-add-payment pattern.

    Also credits Customer.balance, exactly like every other money-moving
    path in this app does: paying off an unpaid Payment credits its amount
    (matching _mark_payment_fully_paid), and a new paid prepayment credits
    its amount too (matching add_payment's pre_payment branch). Customer.balance
    is not a display convenience -- it's an eagerly-maintained running ledger
    (decremented the moment an unpaid Payment is created at every such call
    site, credited the moment one is confirmed paid) read directly by the
    dashboard, customer detail view, receipts, and every other WhatsApp
    message. An earlier version of this helper deliberately skipped it,
    which was wrong: skipping it here would leave Customer.balance stale
    everywhere else it's read after a self-service Whish payment, even
    though the underlying Payment rows are correctly updated. Ends by
    calling apply_customer_balance_to_unpaid_payments, matching
    add_payment's own pattern, so any pre-existing credit combines with
    this payment to settle anything else newly payable. Caller commits."""
    remaining = float(attempt.amount)
    applied_to_debt = 0.0
    unpaid = Payment.query.filter_by(
        customer_id=customer.id, tenant_id=customer.tenant_id, paid=False, pre_payment=False
    ).order_by(Payment.date.asc()).all()

    for payment in unpaid:
        if remaining <= 0:
            break
        if remaining >= payment.amount:
            payment.paid = True
            payment.paid_at = datetime.utcnow()
            payment.collected_via = 'whish'
            payment.whish_transaction_number = attempt.whish_transaction_number
            customer.balance += payment.amount
            remaining -= payment.amount
            applied_to_debt += payment.amount
        # else: leave this and every later (ordered oldest-first) payment
        # untouched -- a partial amount is never applied against a single due.

    prepayment = None
    if remaining > 0:
        prepayment = Payment(
            tenant_id=customer.tenant_id, customer_id=customer.id,
            amount=remaining, currency=attempt.currency,
            paid=True, paid_at=datetime.utcnow(), pre_payment=True,
            collected_via='whish',
            whish_transaction_number=attempt.whish_transaction_number,
            reason='Prepayment via self-service Whish payment page',
        )
        db.session.add(prepayment)
        customer.balance += remaining

    attempt.applied_to_debt = applied_to_debt
    attempt.applied_as_prepayment = remaining
    if prepayment:
        db.session.flush()  # get prepayment.id before assigning the FK
        attempt.prepayment_id = prepayment.id
    apply_customer_balance_to_unpaid_payments(customer)
    return applied_to_debt, remaining, prepayment


@app.route('/api/pay/t/<slug>/checkout', methods=['POST'])
@limiter.limit("10 per minute")
def public_tenant_pay_checkout(slug):
    tenant = Tenant.query.filter_by(public_pay_slug=slug).first()
    if not tenant or not modules.is_enabled(tenant, 'whish_payments'):
        return jsonify({"error": "not found"}), 404

    body = request.get_json(silent=True) or {}
    customer_id = body.get('customer_id')
    amount = body.get('amount')
    customer = Customer.query.filter_by(id=customer_id, tenant_id=tenant.id).first()
    if not customer or not amount:
        return jsonify({"error": "not found"}), 404  # generic, not a leaky 400 that confirms customer_id validity
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return jsonify({"error": "not found"}), 404
    if amount <= 0:
        return jsonify({"error": "not found"}), 404

    settings = TenantWhishSettings.query.filter_by(tenant_id=tenant.id, enabled=True).first()
    if not settings or not settings.whish_channel or not settings.whish_secret:
        return jsonify({"msg": "Whish payments are not currently available for this business."}), 503

    bs = BusinessSettings.query.filter_by(tenant_id=tenant.id).first()
    # The generic page has no single Payment to inherit a currency from --
    # use the tenant's own reporting currency, matching the original
    # per-link flow's Whish-supported-currency guard (Task 6).
    currency = bs.reporting_currency if bs else 'USD'
    if currency not in ('USD', 'LBP'):
        return jsonify({"msg": "Online payment isn't available in this business's currency."}), 400

    attempt = CustomerWhishPaymentAttempt(
        tenant_id=tenant.id, customer_id=customer.id,
        amount=amount, currency=currency,
        callback_token=secrets.token_urlsafe(32),
    )
    db.session.add(attempt)
    db.session.flush()  # assign attempt.id before building external_id

    external_id = f"cwpa-{attempt.id}-{secrets.token_hex(4)}"
    requestee = settings.display_name_override or (bs.business_name if bs else tenant.name)
    target = (bs.mobile if bs else '') or ''

    try:
        collect_url = whish_billing.create_payment(
            external_id=external_id,
            amount=amount,
            currency=currency,
            callback_token=attempt.callback_token,
            requestee=requestee,
            target=target,
            email="",  # same resolved decision as Task 8's per-link checkout
            invoice=f"{customer.name} - {customer.phone}",
            # This feature's own callback routes, not platform billing's or
            # the per-link flow's -- see whish_billing.create_payment's own
            # docstring for why this parameter exists at all.
            success_path='/api/pay-attempt/success',
            failure_path='/api/pay-attempt/failure',
            **_whish_base_url_kwargs(tenant.id),
        )
    except whish_billing.WhishAPIError as e:
        logging.error(f"Whish checkout failed for CustomerWhishPaymentAttempt {attempt.id}: {e}")
        return jsonify({"msg": "Could not start the Whish checkout. Please try again shortly."}), 502

    attempt.whish_external_id = external_id
    db.session.commit()
    return jsonify({"redirect": collect_url}), 200


@app.route('/api/pay-attempt/success', methods=['GET'])
@limiter.limit("30 per minute")
def customer_whish_attempt_success():
    """Public: Whish redirects the customer's browser here after payment on
    the tenant-wide self-service page. Same token-match security model as
    Task 9's per-link success callback -- see that route's docstring."""
    external_id = request.args.get('order')
    token = request.args.get('token') or ''
    attempt = CustomerWhishPaymentAttempt.query.filter_by(whish_external_id=external_id).first()

    if (not attempt or attempt.status != 'pending'
            or not secrets.compare_digest(attempt.callback_token, token)):
        logging.warning(f"Customer-Whish attempt success callback rejected: order={external_id}")
        tenant = db.session.get(Tenant, attempt.tenant_id) if attempt else None
        slug = tenant.public_pay_slug if tenant else 'invalid'
        return redirect(f"{_public_base_url(attempt.tenant_id if attempt else None)}/pay-business?slug={slug}&status=error")

    # TBD: exact query-param name Whish's real success callback uses for the
    # transaction number -- same unresolved-fact caveat as Task 9's callback
    # (app.py's customer_whish_success), not re-guessed here.
    attempt.whish_transaction_number = request.args.get('transactionNumber') or request.args.get('transaction_id')
    customer = db.session.get(Customer, attempt.customer_id)
    _apply_whish_debt_then_prepayment(customer, attempt)
    attempt.status = 'succeeded'
    attempt.completed_at = datetime.utcnow()
    db.session.commit()

    try:
        # customer.balance is now correctly moved by _apply_whish_debt_then_prepayment
        # (see its docstring) -- same context shape Task 9's per-link callback
        # and the manual mark-paid flow already use.
        send_whatsapp_message(customer, 'payment_paid', context={
            'amount': float(attempt.amount),
            'balance': float(customer.balance),
        })
    except Exception as e:
        logging.warning(f"payment_paid WhatsApp notification failed after self-service Whish success (attempt {attempt.id}): {e}")

    tenant = db.session.get(Tenant, attempt.tenant_id)
    return redirect(f"{_public_base_url(tenant.id)}/pay-business?slug={tenant.public_pay_slug}&status=success")


@app.route('/api/pay-attempt/failure', methods=['GET'])
@limiter.limit("30 per minute")
def customer_whish_attempt_failure():
    external_id = request.args.get('order')
    token = request.args.get('token') or ''
    attempt = CustomerWhishPaymentAttempt.query.filter_by(whish_external_id=external_id).first()
    if attempt and attempt.status == 'pending' and secrets.compare_digest(attempt.callback_token, token):
        attempt.status = 'failed'
        db.session.commit()
    tenant = db.session.get(Tenant, attempt.tenant_id) if attempt else None
    slug = tenant.public_pay_slug if tenant else 'invalid'
    return redirect(f"{_public_base_url(attempt.tenant_id if attempt else None)}/pay-business?slug={slug}&status=failed")


@app.route('/api/pay/<view_token>', methods=['GET'])
@limiter.limit("30 per minute")
def public_pay_view(view_token):
    """Public, unauthenticated: a customer opens this from a WhatsApp/email
    link, possibly days after it was sent. Never distinguishes *why* a token
    is invalid (never-existed vs. expired vs. stale vs. wrong) -- same shape,
    same status, regardless of reason. See the spec's Security model,
    "No enumeration surface". Rate-limited (Task 1) since this is a public,
    token-guessing-adjacent surface."""
    link = CustomerPaymentLink.query.filter_by(view_token=view_token).first()
    invalid_response = {
        "valid": False,
        "message": "This payment link is no longer valid. Please contact the business that sent it to you.",
    }
    if not link:
        return jsonify(invalid_response), 200
    link_tenant = db.session.get(Tenant, link.tenant_id)
    if not link_tenant or not modules.is_enabled(link_tenant, 'whish_payments'):
        return jsonify(invalid_response), 200
    if link.status == 'stale' or link.status == 'expired':
        return jsonify(invalid_response), 200
    if link.status == 'pending' and link.expires_at < datetime.utcnow():
        link.status = 'expired'
        db.session.commit()
        return jsonify(invalid_response), 200
    # 'pending', 'succeeded', 'failed' are all viewable -- see spec's Testing
    # approach ("already-succeeded link's view page still renders").
    return jsonify({
        "valid": True,
        "amount": float(link.amount),
        "currency": link.currency,
        "customer_name": link.customer.name,
        "status": link.status,
    }), 200


@app.route('/api/pay/<view_token>/checkout', methods=['POST'])
@limiter.limit("10 per minute")
def public_pay_checkout(view_token):
    link = CustomerPaymentLink.query.filter_by(view_token=view_token).first()
    if not link:
        return jsonify({"msg": "Payment link not found."}), 404
    link_tenant = db.session.get(Tenant, link.tenant_id)
    if not link_tenant or not modules.is_enabled(link_tenant, 'whish_payments'):
        return jsonify({"msg": "Payment link not found."}), 404
    if link.status != 'pending' or link.expires_at < datetime.utcnow():
        return jsonify({"msg": "This payment link is no longer valid."}), 409

    tenant_whish = TenantWhishSettings.query.filter_by(tenant_id=link.tenant_id, enabled=True).first()
    if not tenant_whish or not tenant_whish.whish_channel or not tenant_whish.whish_secret:
        logging.error(f"Checkout attempted on link {link.id} but tenant {link.tenant_id} has no active Whish settings.")
        return jsonify({"msg": "Whish payments are not currently available for this business."}), 503

    business_settings = BusinessSettings.query.filter_by(tenant_id=link.tenant_id).first()
    customer = link.customer
    requestee = tenant_whish.display_name_override or (business_settings.business_name if business_settings else "ServiceBills")
    target = (business_settings.mobile if business_settings else '') or ''
    # Customer.phone identifies the payer on the tenant's own Whish dashboard --
    # see Resolved product decision #5. No Customer.email column exists or is
    # being added; email="" is passed to the shared whish_billing client (see
    # this task's judgment-call note in the plan for why that's safe).
    invoice = f"{customer.name} - {customer.phone}"
    external_id = f"cpl-{link.id}-{secrets.token_hex(4)}"

    try:
        collect_url = whish_billing.create_payment(
            external_id=external_id,
            amount=float(link.amount),
            currency=link.currency,
            callback_token=link.callback_token,
            requestee=requestee,
            target=target,
            email="",
            invoice=invoice,
            # This feature's own callback routes (Task 9), not platform
            # billing's -- see whish_billing.create_payment's own docstring
            # for why this parameter exists at all.
            success_path='/api/customer-whish/success',
            failure_path='/api/customer-whish/failure',
            **_whish_base_url_kwargs(link.tenant_id),
        )
    except whish_billing.WhishAPIError as e:
        logging.error(f"Whish checkout failed for CustomerPaymentLink {link.id}: {e}")
        return jsonify({"msg": "Could not start the Whish checkout. Please try again shortly."}), 502

    link.whish_external_id = external_id
    db.session.commit()
    return jsonify({"redirect": collect_url}), 200


@app.route('/api/customer-whish/success', methods=['GET'])
@limiter.limit("30 per minute")
def customer_whish_success():
    """Public: Whish redirects the customer's browser here after payment.
    See the spec's Security model for why this is a token-match model (same
    as platform billing) rather than a signed webhook, and why the stakes
    are higher here (a forged callback here defrauds the TENANT's customer
    relationship, not just the tenant's own account -- see Security model)."""
    external_id = request.args.get('order')
    token = request.args.get('token') or ''
    link = CustomerPaymentLink.query.filter_by(whish_external_id=external_id).first()

    if (not link or link.status != 'pending'
            or not secrets.compare_digest(link.callback_token, token)
            or link.expires_at < datetime.utcnow()):
        logging.warning(f"Customer-Whish success callback rejected: order={external_id}")
        return redirect(f"{_public_base_url(link.tenant_id if link else None)}/pay?token={link.view_token if link else 'invalid'}&status=error")

    payment = db.session.get(Payment, link.payment_id)
    customer = db.session.get(Customer, link.customer_id)
    # Reuses the exact same state transition the manual "mark paid" path
    # already produces -- not a duplicated balance-adjustment implementation.
    # current_user=None: no staff involved, the customer paid directly (see
    # _mark_payment_fully_paid's own docstring for why that's a safe default).
    _mark_payment_fully_paid(payment, customer, current_user=None)

    link.status = 'succeeded'
    link.completed_at = datetime.utcnow()
    # TBD: exact query-param name Whish's real success callback uses for the
    # transaction number -- unconfirmed, no real Whish credentials exist in
    # any environment for this codebase today (same caveat the platform-
    # billing callback already carries). Degrades safely: None here doesn't
    # block payment.paid/balance from updating, it only leaves Task 13's
    # report column empty until this is confirmed against a real payload.
    link.whish_transaction_number = request.args.get('transactionNumber') or request.args.get('transaction_id')
    # Task 15's amendment: set the same two signals the tenant-wide
    # self-service page (Task 18) sets, so Task 13's report and the
    # PaymentsView.js "collected by" display don't have to special-case
    # which of the two Whish flows collected a given payment.
    payment.collected_via = 'whish'
    payment.whish_transaction_number = link.whish_transaction_number
    db.session.commit()

    try:
        send_whatsapp_message(customer, 'payment_paid', context={'amount': float(payment.amount), 'balance': float(customer.balance)})
    except Exception as e:
        logging.warning(f"payment_paid WhatsApp notification failed after Whish success (link {link.id}): {e}")

    return redirect(f"{_public_base_url(link.tenant_id)}/pay?token={link.view_token}&status=success")


@app.route('/api/customer-whish/failure', methods=['GET'])
@limiter.limit("30 per minute")
def customer_whish_failure():
    external_id = request.args.get('order')
    token = request.args.get('token') or ''
    link = CustomerPaymentLink.query.filter_by(whish_external_id=external_id).first()
    if link and link.status == 'pending' and secrets.compare_digest(link.callback_token, token):
        link.status = 'failed'
        db.session.commit()
    return redirect(f"{_public_base_url(link.tenant_id if link else None)}/pay?token={link.view_token if link else 'invalid'}&status=failed")


@app.route('/api/customers/<int:customer_id>/payments/<int:payment_id>/whish-link/resend', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('whish_payments')
def resend_customer_payment_link(customer_id, payment_id):
    """Generate a fresh CustomerPaymentLink for an existing pending Payment.
    Leaves any prior link for that Payment alone -- the old link is left to
    expire/go stale naturally rather than being explicitly revoked, per the
    spec. Unlike Task 6's auto-generation helper (which only checks
    TenantWhishSettings.enabled), this re-checks the plan limit directly --
    a staff member is actively clicking this right now and deserves an
    accurate "you need to upgrade" message, not a silent no-op."""
    payment = tenant_query(Payment).filter_by(id=payment_id, customer_id=customer_id).first()
    if not payment:
        return jsonify({"msg": "Payment not found."}), 404
    if payment.paid:
        return jsonify({"msg": "This payment is already paid -- nothing to send a link for."}), 409

    tenant = current_tenant()
    whish_settings = tenant_query(TenantWhishSettings).filter_by(enabled=True).first()
    if not whish_settings:
        return jsonify({"msg": "Whish customer payments are not configured for this business yet."}), 402

    customer = tenant_query(Customer).filter_by(id=customer_id).first()
    link = new_for_tenant(
        CustomerPaymentLink,
        customer_id=customer_id, payment_id=payment_id,
        amount=payment.amount, currency=payment.currency or 'USD',
        view_token=secrets.token_urlsafe(32), callback_token=secrets.token_urlsafe(32),
        status='pending', expires_at=datetime.utcnow() + timedelta(days=7),
    )
    db.session.add(link)
    db.session.commit()

    # Query-string token, not a path segment -- see PublicPaymentView.js's
    # own note (Task 10) for why /pay/<token> breaks this build's relative
    # asset paths (needed for the Electron packaging).
    pay_url = f"{_public_base_url(tenant.id)}/pay?token={link.view_token}"
    return jsonify({"view_token": link.view_token, "pay_url": pay_url}), 200


@app.route('/api/customers/<int:customer_id>/payments/<int:payment_id>/whish-link/email', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('whish_payments')
def email_customer_payment_link(customer_id, payment_id):
    """Send a payment link to a staff-typed, ad-hoc email address -- this
    codebase has no persisted Customer.email column and isn't adding one
    (Resolved product decision #5), so the address is never stored."""
    data = request.json or {}
    to_email = (data.get('email') or '').strip()
    pay_url = (data.get('pay_url') or '').strip()
    if not to_email or not pay_url:
        return jsonify({"msg": "email and pay_url are required."}), 400

    payment = tenant_query(Payment).filter_by(id=payment_id, customer_id=customer_id).first()
    if not payment:
        return jsonify({"msg": "Payment not found."}), 404

    business_settings = tenant_query(BusinessSettings).first()
    business_name = business_settings.business_name if business_settings else "ServiceBills"
    try:
        email_util.send(
            to=to_email,
            subject=f"Payment link from {business_name}",
            body=f"Here is your payment link: {pay_url}",
        )
    except Exception as e:
        logging.error(f"Failed to email payment link (payment {payment_id}): {e}")
        return jsonify({"msg": "Could not send the email. Please try again."}), 502
    return jsonify({"message": "Email sent."}), 200


@app.route('/api/whatsapp/subscribe-waba', methods=['POST'])
@jwt_required()
@admin_required()
@require_module('whatsapp')
def subscribe_waba():
    try:
        settings = tenant_query(WhatsAppSettings).first()
        if not settings or not settings.access_token or not settings.business_account_id:
            return jsonify({'error': 'Please configure your WABA ID and Access Token first.'}), 400
        api_ver = settings.api_version or 'v19.0'
        url = f"https://graph.facebook.com/{api_ver}/{settings.business_account_id}/subscribed_apps"
        headers = {'Authorization': f"Bearer {settings.access_token}"}
        resp = requests.post(url, headers=headers, timeout=10)
        if resp.ok and resp.json().get('success'):
            return jsonify({'message': 'Successfully linked Webhook to your Meta Business Account! Live messages will now be received.'}), 200
        return jsonify({'error': f"Meta API Error: {resp.text}"}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _parse_meta_error(resp):
    """Meta's template-management errors carry the actionable message under
    error.error_user_msg (shown to end users) or error.message (developer-
    facing) -- surface it verbatim rather than a generic failure, matching
    the pattern already used for Whish checkout rejections."""
    try:
        err = resp.json().get('error', {})
        return err.get('error_user_msg') or err.get('message') or resp.text
    except Exception:
        return resp.text


@app.route('/api/whatsapp/templates', methods=['GET'])
@jwt_required()
@require_module('whatsapp')
def get_whatsapp_templates():
    templates = tenant_query(WhatsAppTemplate).order_by(WhatsAppTemplate.created_at.desc()).all()
    return jsonify({'templates': [t.to_dict() for t in templates]}), 200


@app.route('/api/whatsapp/templates/sync', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('whatsapp')
def sync_whatsapp_templates():
    settings = tenant_query(WhatsAppSettings).first()
    if not settings or settings.mode != 'api':
        return jsonify({'error': 'WhatsApp API mode is not configured for this account.'}), 400
    if not plans.limits(current_tenant().plan)["whatsapp_api"]:
        return jsonify({'error': 'WhatsApp API mode requires an upgraded plan.'}), 402
    if not settings.access_token or not settings.business_account_id:
        return jsonify({'error': 'Please configure your WABA ID and Access Token first.'}), 400
    try:
        synced = wa_messages.sync_templates(sys.modules[__name__], settings)
        db.session.commit()
        return jsonify({'message': f'Synced {synced} template(s) from Meta.',
                         'templates': [t.to_dict() for t in tenant_query(WhatsAppTemplate).all()]}), 200
    except wa_messages.SyncError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


_ALLOWED_TEMPLATE_CATEGORIES = {'MARKETING', 'UTILITY'}


def _validate_template_components(components):
    """Server-side shape validation before ever calling Meta -- catches the
    cheap mistakes locally so a tenant isn't waiting on a round-trip to Meta
    just to learn BODY was missing. Meta's own API remains the final word on
    anything more subtle (policy, wording, button-count limits)."""
    has_body = False
    for c in components or []:
        if not isinstance(c, dict):
            return "Each component must be an object with a 'type' field."
        ctype = c.get('type') or ''
        if not isinstance(ctype, str):
            return "Each component's 'type' must be a string."
        if ctype.upper() == 'BODY':
            has_body = True
            text = c.get('text', '')
            var_count = len(re.findall(r'\{\{(\d+)\}\}', text))
            example = (c.get('example') or {}).get('body_text')
            if var_count > 0 and not example:
                return f"BODY has {var_count} variable(s) but no sample values were provided."
    if not has_body:
        return "A template must have a BODY component."
    return None


def _create_template_on_meta(settings, name, language, category, components, **row_fields):
    """Submit a template to the tenant's WABA and add its local row (caller
    commits). Returns (row, None) or (None, plain-language Meta error)."""
    api_version = settings.api_version or 'v19.0'
    url = f'https://graph.facebook.com/{api_version}/{settings.business_account_id}/message_templates'
    headers = {'Authorization': f'Bearer {settings.access_token}', 'Content-Type': 'application/json'}
    payload = {'name': name, 'language': language, 'category': category, 'components': components}
    resp = requests.post(url, headers=headers, json=payload, timeout=15)
    if not resp.ok:
        return None, _parse_meta_error(resp)
    body = resp.json()
    row = WhatsAppTemplate(tenant_id=settings.tenant_id, name=name, language=language, category=category,
                           status=body.get('status', 'PENDING'), components=components,
                           meta_template_id=body.get('id'), **row_fields)
    db.session.add(row)
    return row, None


@app.route('/api/whatsapp/templates', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('whatsapp')
def create_whatsapp_template():
    settings = tenant_query(WhatsAppSettings).first()
    if not settings or settings.mode != 'api':
        return jsonify({'error': 'WhatsApp API mode is not configured for this account.'}), 400
    if not plans.limits(current_tenant().plan)["whatsapp_api"]:
        return jsonify({'error': 'WhatsApp API mode requires an upgraded plan.'}), 402
    if not settings.access_token or not settings.business_account_id:
        return jsonify({'error': 'Please configure your WABA ID and Access Token first.'}), 400

    data = request.json or {}
    name = (data.get('name') or '').strip()
    language = (data.get('language') or '').strip()
    category = (data.get('category') or '').strip().upper()
    components = data.get('components') or []

    if not name or not language:
        return jsonify({'error': 'Name and language are required.'}), 400
    if category not in _ALLOWED_TEMPLATE_CATEGORIES:
        return jsonify({'error': f"Category must be one of {sorted(_ALLOWED_TEMPLATE_CATEGORIES)}."}), 400
    error = _validate_template_components(components)
    if error:
        return jsonify({'error': error}), 400

    try:
        row, meta_error = _create_template_on_meta(settings, name, language, category, components)
        if meta_error:
            return jsonify({'error': meta_error}), 400
        db.session.commit()
        return jsonify({'message': 'Template submitted to Meta for review.', 'template': row.to_dict()}), 201
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/whatsapp/templates/<int:template_id>', methods=['PUT'])
@jwt_required()
@admin_or_finance_required()
@require_module('whatsapp')
def update_whatsapp_template(template_id):
    settings = tenant_query(WhatsAppSettings).first()
    if not settings or settings.mode != 'api':
        return jsonify({'error': 'WhatsApp API mode is not configured for this account.'}), 400
    if not plans.limits(current_tenant().plan)["whatsapp_api"]:
        return jsonify({'error': 'WhatsApp API mode requires an upgraded plan.'}), 402
    row = tenant_query(WhatsAppTemplate).filter_by(id=template_id).first()
    if not row:
        return jsonify({'error': 'Template not found.'}), 404
    if row.status == 'APPROVED':
        return jsonify({'error': 'An approved template cannot be edited here -- change its wording in the Message Templates list, or create a new template.'}), 400
    if not row.meta_template_id:
        return jsonify({'error': 'This template has no known Meta template ID to edit.'}), 400

    data = request.json or {}
    components = data.get('components') or row.components
    error = _validate_template_components(components)
    if error:
        return jsonify({'error': error}), 400

    try:
        api_version = settings.api_version or 'v19.0'
        url = f'https://graph.facebook.com/{api_version}/{row.meta_template_id}'
        headers = {'Authorization': f'Bearer {settings.access_token}', 'Content-Type': 'application/json'}
        resp = requests.post(url, headers=headers, json={'components': components}, timeout=15)
        if not resp.ok:
            return jsonify({'error': _parse_meta_error(resp)}), 400
        row.components = components
        row.status = 'PENDING'
        row.rejected_reason = None
        row.updated_at = datetime.utcnow()
        db.session.commit()
        return jsonify({'message': 'Template updated and resubmitted for review.', 'template': row.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/whatsapp/templates/<int:template_id>', methods=['DELETE'])
@jwt_required()
@admin_or_finance_required()
@require_module('whatsapp')
def delete_whatsapp_template(template_id):
    settings = tenant_query(WhatsAppSettings).first()
    if not settings or settings.mode != 'api':
        return jsonify({'error': 'WhatsApp API mode is not configured for this account.'}), 400
    row = tenant_query(WhatsAppTemplate).filter_by(id=template_id).first()
    if not row:
        return jsonify({'error': 'Template not found.'}), 404
    try:
        if settings.access_token and settings.business_account_id:
            api_version = settings.api_version or 'v19.0'
            url = f'https://graph.facebook.com/{api_version}/{settings.business_account_id}/message_templates?name={row.name}'
            headers = {'Authorization': f'Bearer {settings.access_token}'}
            resp = requests.delete(url, headers=headers, timeout=10)
            if not resp.ok:
                return jsonify({'error': _parse_meta_error(resp)}), 400
        db.session.delete(row)
        db.session.commit()
        return jsonify({'message': 'Template deleted.'}), 200
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/whatsapp/templates/upload-sample', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('whatsapp')
def upload_whatsapp_template_sample():
    """Uploads a sample media file for a media (image/video/document) HEADER
    component via Meta's resumable-upload API, returning the 'handle' Meta
    requires in the template's example.header_handle at submission time.
    Two-step flow: create an upload session, then upload the file bytes."""
    settings = tenant_query(WhatsAppSettings).first()
    if not settings or settings.mode != 'api':
        return jsonify({'error': 'WhatsApp API mode is not configured for this account.'}), 400
    if not plans.limits(current_tenant().plan)["whatsapp_api"]:
        return jsonify({'error': 'WhatsApp API mode requires an upgraded plan.'}), 402
    upload_app_id = wa_connect.wa_app_identity(settings)[0]
    if not settings.access_token or not upload_app_id:
        return jsonify({'error': 'Please configure your App ID and Access Token first.'}), 400

    file = request.files.get('file')
    if not file:
        return jsonify({'error': 'No file provided.'}), 400
    file_bytes = file.read()

    try:
        api_version = settings.api_version or 'v19.0'
        session_url = f'https://graph.facebook.com/{api_version}/{upload_app_id}/uploads'
        session_resp = requests.post(session_url, params={
            'file_length': len(file_bytes),
            'file_type': file.mimetype or 'application/octet-stream',
            'access_token': settings.access_token,
        }, timeout=15)
        if not session_resp.ok:
            return jsonify({'error': _parse_meta_error(session_resp)}), 400
        upload_session_id = session_resp.json().get('id')
        if not upload_session_id:
            return jsonify({'error': 'Meta did not return an upload session ID.'}), 400

        upload_url = f'https://graph.facebook.com/{api_version}/{upload_session_id}'
        upload_headers = {'Authorization': f'OAuth {settings.access_token}'}
        upload_resp = requests.post(upload_url, headers=upload_headers, data=file_bytes, timeout=30)
        if not upload_resp.ok:
            return jsonify({'error': _parse_meta_error(upload_resp)}), 400
        handle = upload_resp.json().get('h')
        if not handle:
            return jsonify({'error': 'Meta did not return an upload handle.'}), 400
        return jsonify({'header_handle': handle}), 200
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


_template_def_cache = {}

def normalize_whatsapp_phone(phone_raw):
    """
    Normalizes a phone number to international E.164 format (digits only, no leading zeros).
    If a local number starting with 0 or <= 9 digits is provided, attempts to prepend the business's country code.
    """
    if not phone_raw:
        return ''
    phone = ''.join(filter(str.isdigit, str(phone_raw)))
    if not phone:
        return ''
    
    if phone.startswith('0'):
        phone = phone.lstrip('0')
        
    # If phone is local (<= 9 digits) without country code, infer and prepend country code
    if len(phone) <= 9 and not (phone.startswith('961') or phone.startswith('20') or phone.startswith('966') or phone.startswith('971')):
        try:
            biz = tenant_query(BusinessSettings).first()
            if biz and biz.mobile:
                biz_digits = ''.join(filter(str.isdigit, str(biz.mobile)))
                if biz_digits.startswith('20') and len(biz_digits) >= 12:
                    return '20' + phone
                elif biz_digits.startswith('966') and len(biz_digits) >= 12:
                    return '966' + phone
                elif biz_digits.startswith('961') and len(biz_digits) >= 10:
                    return '961' + phone
                elif len(biz_digits) > 8:
                    cc_len = len(biz_digits) - len(phone)
                    if 1 <= cc_len <= 4:
                        return biz_digits[:cc_len] + phone
            # Fallback: check most common country code in Customer table
            sample_cust = tenant_query(Customer).filter(Customer.phone != None).first()
            if sample_cust and sample_cust.phone:
                c_phone = ''.join(filter(str.isdigit, str(sample_cust.phone)))
                if c_phone.startswith('961') and len(c_phone) >= 10:
                    return '961' + phone
                elif c_phone.startswith('20') and len(c_phone) >= 12:
                    return '20' + phone
            # Default fallback for Lebanon if <= 8 digits (e.g. 3261036, 70123456, 81246333)
            if len(phone) in (7, 8):
                return '961' + phone
        except Exception:
            pass
            
    return phone

def get_meta_template_definition(settings, template_name):
    """
    Retrieves template definition from Meta Business Manager (or in-memory cache).
    Returns dict like {'name': '...', 'language': '...', 'components': [...]} or None.
    """
    if not settings or not settings.access_token:
        return None
    
    account_id = settings.business_account_id or settings.phone_number_id
    if not account_id:
        return None

    cache_key = (account_id, template_name)
    now = time.time()
    if cache_key in _template_def_cache:
        ts, tmpl_def = _template_def_cache[cache_key]
        # 10 min for a found template; a failed lookup (None) is remembered
        # for 60s so a bulk send doesn't repeat the (up to 5s) failing request
        # once per recipient.
        if now - ts < (600 if tmpl_def is not None else 60):
            return tmpl_def

    try:
        api_version = settings.api_version or 'v19.0'
        url = f'https://graph.facebook.com/{api_version}/{account_id}/message_templates?name={template_name}'
        headers = {'Authorization': f'Bearer {settings.access_token}'}
        resp = requests.get(url, headers=headers, timeout=5)
        if resp.ok:
            data = resp.json().get('data', [])
            for t in data:
                if t.get('name') == template_name and t.get('status') == 'APPROVED':
                    _template_def_cache[cache_key] = (now, t)
                    return t
            if data:
                _template_def_cache[cache_key] = (now, data[0])
                return data[0]
    except Exception as e:
        logging.warning(f"Could not fetch template def for {template_name}: {e}")

    _template_def_cache[cache_key] = (now, None)
    return None

def build_meta_template_payload(settings, template_name, default_language='en', user_body_params=None, user_header_params=None,
                                user_url_param=None):
    """
    Intelligently builds components and template dict matching Meta's exact template definition
    to prevent Error 132012 (Parameter format does not match format in the created template).
    A URL button's variable is `user_url_param`, or else the first body param.
    """
    if user_body_params is None:
        user_body_params = []
    if isinstance(user_body_params, (str, int, float)):
        user_body_params = [str(user_body_params)]
    elif not isinstance(user_body_params, list):
        user_body_params = list(user_body_params)

    tmpl_def = get_meta_template_definition(settings, template_name)
    
    lang_code = default_language or 'en'
    if tmpl_def and tmpl_def.get('language'):
        lang_code = tmpl_def.get('language')

    components = []

    if tmpl_def and tmpl_def.get('components'):
        # 1. HEADER Component
        header_comp = next((c for c in tmpl_def.get('components', []) if c.get('type', '').upper() == 'HEADER'), None)
        if header_comp:
            fmt = header_comp.get('format', '').upper()
            if fmt in ('IMAGE', 'VIDEO', 'DOCUMENT'):
                media_url = None
                if user_header_params and isinstance(user_header_params, (str, dict)):
                    media_url = user_header_params if isinstance(user_header_params, str) else user_header_params.get('link')
                elif isinstance(user_header_params, list) and user_header_params:
                    media_url = user_header_params[0]
                
                if not media_url:
                    ex = header_comp.get('example', {})
                    if isinstance(ex, dict):
                        handles = ex.get('header_handle') or ex.get('header_url') or []
                        if handles and isinstance(handles, list) and len(handles) > 0:
                            cand = str(handles[0])
                            if cand.startswith('http://') or cand.startswith('https://'):
                                media_url = cand
                
                if not media_url or not (str(media_url).startswith('http://') or str(media_url).startswith('https://')):
                    if fmt == 'IMAGE':
                        media_url = "https://images.unsplash.com/photo-1557804506-669a67965ba0?auto=format&fit=crop&w=800&q=80"
                    elif fmt == 'VIDEO':
                        media_url = "https://www.w3schools.com/html/mov_bbb.mp4"
                    else:
                        media_url = "https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf"
                
                if fmt == 'IMAGE':
                    components.append({'type': 'header', 'parameters': [{'type': 'image', 'image': {'link': str(media_url)}}]})
                elif fmt == 'VIDEO':
                    components.append({'type': 'header', 'parameters': [{'type': 'video', 'video': {'link': str(media_url)}}]})
                elif fmt == 'DOCUMENT':
                    components.append({'type': 'header', 'parameters': [{'type': 'document', 'document': {'link': str(media_url), 'filename': 'document.pdf'}}]})
            elif fmt == 'TEXT':
                header_text = header_comp.get('text', '')
                matches = re.findall(r'\{\{(\d+)\}\}', header_text)
                if matches:
                    val = user_header_params if isinstance(user_header_params, str) else (user_header_params[0] if isinstance(user_header_params, list) and user_header_params else "Notification")
                    components.append({'type': 'header', 'parameters': [{'type': 'text', 'text': str(val)}]})

        # 2. BODY Component
        body_comp = next((c for c in tmpl_def.get('components', []) if c.get('type', '').upper() == 'BODY'), None)
        if body_comp and body_comp.get('text'):
            matches = re.findall(r'\{\{(\d+)\}\}', body_comp['text'])
            expected_count = max([int(m) for m in matches]) if matches else 0
            
            if expected_count > 0:
                params_to_send = list(user_body_params)
                while len(params_to_send) < expected_count:
                    fallback_val = params_to_send[-1] if params_to_send else "-"
                    params_to_send.append(fallback_val)
                params_to_send = params_to_send[:expected_count]
                
                components.append({
                    'type': 'body',
                    'parameters': [{'type': 'text', 'text': str(val) if str(val).strip() else '-'} for val in params_to_send]
                })
            # If expected_count == 0, omit body component to prevent Error 132012

        # 3. BUTTONS Component
        buttons_comp = next((c for c in tmpl_def.get('components', []) if c.get('type', '').upper() == 'BUTTONS'), None)
        if buttons_comp and buttons_comp.get('buttons'):
            for idx, btn in enumerate(buttons_comp['buttons']):
                if btn.get('type', '').upper() == 'URL' and '{{1}}' in btn.get('url', ''):
                    url_value = user_url_param if user_url_param is not None else next(iter(user_body_params), 'offer')
                    url_param = str(url_value).replace(' ', '-')
                    components.append({
                        'type': 'button',
                        'sub_type': 'url',
                        'index': str(idx),
                        'parameters': [{'type': 'text', 'text': url_param}]
                    })
    else:
        if user_body_params:
            components.append({
                'type': 'body',
                'parameters': [{'type': 'text', 'text': str(val)} for val in user_body_params if str(val).strip()]
            })

    template_dict = {
        'name': template_name,
        'language': {'code': lang_code},
    }
    if components:
        template_dict['components'] = components
    
    return template_dict


def send_reseller_whatsapp(tenant_id, reseller_id, name, phone, event_type, context):
    """Send a reseller_* template to a reseller. send_whatsapp_message expects a
    customer-shaped object; resellers aren't customers, so pass a stand-in that
    carries tenant_id -- without it the sender raised AttributeError, swallowed
    by its own catch-all, and no reseller message was sent from 2026-07-17
    (a93cffb) on. Takes plain values so it is safe in a background greenlet."""
    recipient = SimpleNamespace(tenant_id=tenant_id, id=reseller_id, name=name, phone=phone,
                                whatsapp_notifications_enabled=True, balance=0)
    try:
        res = send_whatsapp_message(recipient, event_type=event_type, context=context)
    except Exception as wa_error:
        res = {'success': False, 'error': str(wa_error)}
    if not res.get('success') and res.get('status') != 'Skipped':
        logging.warning(f"Reseller WhatsApp [{event_type}] to reseller {reseller_id} not sent: {res.get('error')}")
    return res


def _wa_legacy_params(event_type, customer, context):
    """Body parameters in the fixed order the platform has always sent them."""
    user_body_params = []
    if event_type == 'payment_paid':
        amount_str = f"{float(context.get('amount', 0)):.2f}"
        balance_str = f"{float(context.get('balance', customer.balance)):.2f}"
        user_body_params = [customer.name, amount_str, balance_str]
    elif event_type in ('subscription_created', 'subscription_renewed'):
        expiry_date = str(context.get('expiry_date', ''))
        plan_name = str(context.get('plan_name', customer.subscription_plan.name if customer.subscription_plan else 'N/A'))
        balance_str = f"{float(context.get('balance', customer.balance)):.2f}"
        user_body_params = [customer.name, plan_name, expiry_date, balance_str]
    elif event_type in ('payment_reminder', 'current_balance'):
        balance_str = f"{float(context.get('balance', customer.balance)):.2f}"
        expiry_date = str(context.get('expiry_date', customer.subscription_expiry_date.strftime('%Y-%m-%d') if customer.subscription_expiry_date else 'N/A'))
        user_body_params = [customer.name, balance_str, expiry_date]
    elif event_type == 'payment_link':
        # Deliberately the link's view_token ALONE, no other params -- see
        # this task's design note on why the payment_link template's BODY
        # component must have zero {{n}} placeholders (so
        # user_body_params[0] is free for the URL button's {{1}} without
        # colliding with a body placeholder consuming the same value).
        user_body_params = [context.get('view_token', '')]
    elif event_type == 'bulk_outage':
        user_body_params = [context.get('message', 'an outage occured from the isp , will be repaired soon')]
    elif event_type == 'bulk_maintenance':
        user_body_params = [context.get('location', ''), context.get('estimated_time', '')]
    elif event_type == 'reseller_credit_added':
        amount_str = f"{float(context.get('amount', 0)):.2f}"
        balance_str = f"{float(context.get('balance', 0)):.2f}"
        user_body_params = [amount_str, balance_str]
    elif event_type == 'reseller_discount_applied':
        amount_str = f"{float(context.get('amount', 0)):.2f}"
        balance_str = f"{float(context.get('balance', 0)):.2f}"
        user_body_params = [amount_str, balance_str]
    elif event_type == 'reseller_customer_renewed':
        customer_name = context.get('customer_name', 'Unknown')
        balance_str = f"{float(context.get('balance', 0)):.2f}"
        user_body_params = [customer_name, balance_str]
    elif event_type == 'reseller_payment_collected':
        amount_str = f"{float(context.get('amount', 0)):.2f}"
        balance_str = f"{float(context.get('balance', 0)):.2f}"
        user_body_params = [amount_str, balance_str]
    elif event_type in ('bulk_feature', 'bulk_offer'):
        user_body_params = [context.get('message', '')]
    else:
        if context and isinstance(context.get('variables'), list):
            user_body_params = context.get('variables')
        elif context and context.get('message'):
            user_body_params = [context.get('message')]
    return user_body_params


def _wa_semantic_params(event_type, customer, context):
    """Same values as _wa_legacy_params, keyed by the semantic variable names of
    wa_standard_templates.CATALOG (in that catalog's legacy order), or None for
    events the catalog doesn't cover (custom sends)."""
    context = context or {}
    balance = lambda: f"{float(context.get('balance', customer.balance)):.2f}"
    plan = lambda: str(context.get('plan_name', customer.subscription_plan.name if customer.subscription_plan else 'N/A'))
    expiry = lambda: str(context.get('expiry_date', customer.subscription_expiry_date.strftime('%Y-%m-%d')
                                     if customer.subscription_expiry_date else 'N/A'))
    if event_type == 'payment_paid':
        return {'customer_name': customer.name, 'amount': f"{float(context.get('amount', 0)):.2f}",
                'balance': balance()}
    if event_type in ('subscription_created', 'subscription_renewed'):
        return {'customer_name': customer.name, 'plan': plan(), 'expiry_date': str(context.get('expiry_date', '')),
                'balance': balance()}
    if event_type in ('payment_reminder', 'current_balance'):
        return {'customer_name': customer.name, 'balance': balance(), 'expiry_date': expiry()}
    if event_type == 'payment_link':
        return {'pay_token': context.get('view_token', '')}
    if event_type == 'bulk_outage':
        return {'message': context.get('message', 'an outage occured from the isp , will be repaired soon')}
    if event_type == 'bulk_maintenance':
        return {'location': context.get('location', ''), 'eta': context.get('estimated_time', '')}
    if event_type in ('bulk_feature', 'bulk_offer'):
        return {'message': context.get('message', '')}
    if event_type in ('reseller_credit_added', 'reseller_discount_applied', 'reseller_payment_collected'):
        return {'amount': f"{float(context.get('amount', 0)):.2f}", 'balance': f"{float(context.get('balance', 0)):.2f}"}
    if event_type == 'reseller_customer_renewed':
        return {'customer_name': context.get('customer_name', 'Unknown'),
                'balance': f"{float(context.get('balance', 0)):.2f}"}
    return None


def _wa_template_body_params(settings, template_name, event_type, customer, context):
    """(body params, extra build_meta_template_payload arguments)."""
    legacy = _wa_legacy_params(event_type, customer, context)
    semantic = _wa_semantic_params(event_type, customer, context)
    if semantic is None:
        return legacy, {}
    row = WhatsAppTemplate.query.filter_by(tenant_id=settings.tenant_id, name=template_name) \
        .filter(WhatsAppTemplate.param_map.isnot(None)).first()
    if row is None or not isinstance(row.param_map, list):
        return legacy, {}
    if event_type == 'payment_link' and not row.param_map:
        return legacy, {}
    params = wa_messages.fill_params(sys.modules[__name__], row, semantic, event_type, customer, context)
    # payment_link's URL button normally reads the first body param; with
    # variables in the body it needs the link's token separately.
    return params, ({'user_url_param': semantic['pay_token']} if event_type == 'payment_link' else {})


def send_whatsapp_message(customer, event_type, context=None):
    """
    Sends a WhatsApp message to a customer if the WhatsApp API mode is enabled.

    :param customer:   Customer ORM object (must have .name and .phone)
    :param event_type: 'payment_paid' | 'subscription_renewed'
    :param context:    dict with extra data, e.g. {'amount': 50.0, 'expiry_date': '2026-06-21'}
    """
    if context is None:
        context = {}

    try:
        if not modules.is_enabled(db.session.get(Tenant, customer.tenant_id), 'whatsapp'):
            return {'success': False, 'status': 'Skipped', 'error': 'whatsapp module disabled'}
        if not getattr(customer, 'whatsapp_notifications_enabled', True):
            return {'success': False, 'status': 'Skipped', 'error': 'Customer has WhatsApp notifications disabled'}  # User disabled notifications

        # Scope by the customer's own tenant so this works in any context
        # (request or a future scheduled reminder), not just the request's JWT tenant.
        settings = WhatsAppSettings.query.filter_by(tenant_id=customer.tenant_id).first()
        if not settings or not settings.enabled:
            return {'success': False, 'status': 'Skipped', 'error': 'WhatsApp system notifications disabled in settings'}  # WhatsApp notifications are disabled

        if settings.mode != 'api':
            # Deep-link mode is manual (button in UI) — nothing to auto-send
            return {'success': True, 'status': 'Simulated / Manual', 'details': 'Sent in manual / deep-link mode'}

        # Validate that required API credentials are present
        if not settings.access_token or not settings.phone_number_id:
            logging.warning('WhatsApp API mode is enabled but credentials are missing – skipping send.')
            return {'success': False, 'status': 'Failed', 'error': 'WhatsApp API credentials missing in settings'}
        if wa_connect.blocks_sends(settings):
            # Known-broken automatic connection: fail visibly instead of calling Meta.
            return {'success': False, 'status': 'Failed', 'error': wa_connect.NEEDS_ATTENTION_SEND_ERROR}

        # Normalise the recipient phone number (digits only, no leading +)
        phone = normalize_whatsapp_phone(customer.phone)
        if not phone:
            logging.warning(f'Customer {customer.id} has no valid phone number – skipping WhatsApp send.')
            return {'success': False, 'status': 'Failed', 'error': 'Customer has no valid phone number'}

        # Pick the correct approved template name
        if event_type == 'payment_paid':
            template_name = settings.template_payment_paid or 'payment_confirmation'
        elif event_type == 'subscription_created':
            template_name = settings.template_subscription_created or 'subscription_created'
        elif event_type == 'subscription_renewed':
            template_name = settings.template_subscription_renewed or 'subscription_renewal'
        elif event_type == 'payment_reminder':
            template_name = settings.template_payment_reminder or 'payment_reminder'
        elif event_type == 'current_balance':
            template_name = getattr(settings, 'template_current_balance', None) or 'current_balance'
        elif event_type == 'payment_link':
            template_name = getattr(settings, 'template_payment_link', None) or 'payment_link'
        elif event_type.startswith('reseller_') and event_type in wa_standard_templates.CATALOG:
            template_name = wa_messages.active_name(settings, event_type)
        elif event_type.startswith('bulk_'):
            template_name = getattr(settings, f'template_{event_type}', None)
            if not template_name:
                logging.warning(f'Bulk message missing template_name for {event_type}.')
                return {'success': False, 'status': 'Failed', 'error': f'Missing template name for {event_type}'}
        else:
            logging.warning(f'Unknown WhatsApp event_type "{event_type}" – skipping.')
            return {'success': False, 'status': 'Failed', 'error': f'Unknown event_type {event_type}'}

        api_version = settings.api_version or 'v19.0'
        url = f'https://graph.facebook.com/{api_version}/{settings.phone_number_id}/messages'
        headers = {
            'Authorization': f'Bearer {settings.access_token}',
            'Content-Type': 'application/json',
        }

        # Build template components (header / body parameters). A template
        # submitted from the standard catalog carries a param_map (semantic key
        # per {{n}}) because the tenant may have moved its variables around;
        # every other template keeps the legacy fixed order.
        user_body_params, extra_args = _wa_template_body_params(settings, template_name, event_type, customer, context)

        user_header_params = context.get('header_url') or context.get('image_url') or context.get('media_url')

        template_dict = build_meta_template_payload(
            settings=settings,
            template_name=template_name,
            default_language=wa_messages.language_for(sys.modules[__name__], settings, template_name) or 'en',
            user_body_params=user_body_params,
            user_header_params=user_header_params,
            **extra_args
        )

        payload = {
            'messaging_product': 'whatsapp',
            'to': phone,
            'type': 'template',
            'template': template_dict,
        }

        response = requests.post(url, json=payload, headers=headers, timeout=10)
        if response.ok:
            res_data = response.json()
            msg_id = res_data.get('messages', [{}])[0].get('id', 'Accepted')
            logging.info(f'WhatsApp [{event_type}] sent to customer {customer.id} ({phone}): {res_data}')
            return {'success': True, 'status': 'Sent (Accepted by Meta)', 'details': f'Dispatched to Meta API queue (ID: {msg_id})',
                    'message_id': msg_id if msg_id != 'Accepted' else None}
        else:
            err_json = {}
            try:
                err_json = response.json().get('error', {})
            except:
                pass
            err_msg = err_json.get('message') or err_json.get('error_data', {}).get('details') or response.text
            logging.error(f'WhatsApp API error for customer {customer.id}: {response.status_code} {response.text}')
            wa_connect.note_send_error(sys.modules[__name__], settings, err_json.get('code'), err_msg)
            return {'success': False, 'status': 'Failed', 'error': f'Meta API Error ({response.status_code}): {err_msg}'}

    except Exception as exc:
        # Never let a WhatsApp failure break the main payment flow
        logging.error(f'send_whatsapp_message exception: {exc}')
        traceback.print_exc()
        return {'success': False, 'status': 'Failed', 'error': f'Exception: {str(exc)}'}


@app.route('/api/dashboard', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_dashboard_metrics():
    # start_date/end_date are optional -- when given, they scope the money-flow
    # figures (revenue, expenses) to that period. Customer counts and
    # outstanding balance are current-state snapshots, not flows over a range,
    # so they're intentionally always "as of now" regardless of this filter.
    start_date_str = request.args.get('start_date')
    end_date_str = request.args.get('end_date')
    start_date = datetime.strptime(start_date_str, '%Y-%m-%d') if start_date_str else None
    end_date = (datetime.strptime(end_date_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
                if end_date_str else None)

    total_customers, active_customers, outstanding_balance = tenant_query(Customer).with_entities(
        func.count(Customer.id),
        func.count(db.case((Customer.is_subscription_active.is_(True), 1))),
        func.coalesce(func.sum(db.case((Customer.balance < 0, Customer.balance), else_=0)), 0),
    ).one()

    # Income: the one shared definition (see _customer_income_by_month), with
    # the chosen days taken on the business's own calendar.
    start_day, end_day = _report_days(start_date_str, end_date_str)
    customer_revenue = sum(_customer_income_by_month(start_day, end_day).values())
    # Resellers' customers are billed to the reseller, so what resellers pay in
    # is income too; upstream top-ups are the cost of the service resold.
    reseller_revenue = sum(_reseller_income_by_month(start_day, end_day).values())
    upstream_expenses = sum(_upstream_cost_by_month(start_day, end_day).values())
    total_revenue = float(customer_revenue) + reseller_revenue

    # employee_id set = a payroll payment, regardless of what the category is named.
    expense_query = tenant_query(Expense).filter_by(is_credit=False)
    supplier_query = tenant_query(SupplierPayment)
    # Legacy salary payments predating Expense-based payroll -- still counted.
    legacy_payroll_query = tenant_query(SalaryPayment)
    if start_date:
        expense_query = expense_query.filter(Expense.date >= start_date)
        supplier_query = supplier_query.filter(SupplierPayment.payment_date >= start_date)
        legacy_payroll_query = legacy_payroll_query.filter(SalaryPayment.payment_date >= start_date)
    if end_date:
        expense_query = expense_query.filter(Expense.date <= end_date)
        supplier_query = supplier_query.filter(SupplierPayment.payment_date <= end_date)
        legacy_payroll_query = legacy_payroll_query.filter(SalaryPayment.payment_date <= end_date)

    manual_expenses, payroll_expenses = expense_query.with_entities(
        func.coalesce(func.sum(db.case((Expense.employee_id.is_(None), Expense.amount), else_=0)), 0),
        func.coalesce(func.sum(db.case((Expense.employee_id.isnot(None), Expense.amount), else_=0)), 0),
    ).one()
    supplier_expenses = supplier_query.with_entities(func.coalesce(func.sum(SupplierPayment.amount), 0)).scalar()
    payroll_expenses += legacy_payroll_query.with_entities(func.coalesce(func.sum(SalaryPayment.amount), 0)).scalar()
    total_expenses = manual_expenses + supplier_expenses + payroll_expenses + upstream_expenses
    subscriptions_breakdown_query = db.session.query(
        SubscriptionPlan.name,
        func.count(Customer.id).label('customer_count')
    ).join(Customer, Customer.subscription_plan_id == SubscriptionPlan.id)\
     .filter(Customer.tenant_id == current_tenant_id(), Customer.is_subscription_active == True)\
     .group_by(SubscriptionPlan.name)\
     .order_by(SubscriptionPlan.name)\
     .all()

    subscriptions_breakdown = [
        {'plan_name': name, 'count': count} for name, count in subscriptions_breakdown_query
    ]

    return jsonify({
        'totalCustomers': total_customers,
        'activeCustomers': active_customers,
        'totalRevenue': float(total_revenue),
        'totalExpenses': float(total_expenses),
        'manualExpenses': float(manual_expenses),
        'supplierExpenses': float(supplier_expenses),
        'payrollExpenses': float(payroll_expenses),
        'upstreamExpenses': float(upstream_expenses),
        'customerRevenue': float(customer_revenue),
        'resellerRevenue': float(reseller_revenue),
        'outstandingBalance': float(outstanding_balance),
        'subscriptionsBreakdown': subscriptions_breakdown
    })


@app.route('/api/service-statuses', methods=['GET']) # ADDED: New endpoint for all statuses
@jwt_required()
def get_all_service_statuses():
    statuses = (tenant_query(ServiceStatus)
                .join(Customer)
                .with_entities(ServiceStatus.id, Customer.name.label('customer_name'),
                               ServiceStatus.status, ServiceStatus.last_updated, ServiceStatus.notes)
                .order_by(ServiceStatus.last_updated.desc())
                .all())
    return jsonify([{
        'id': s.id,
        'customer_name': s.customer_name,
        'status': s.status,
        'last_updated': s.last_updated.strftime('%Y-%m-%d %H:%M:%S'),
        'notes': s.notes
    } for s in statuses])



@app.route('/api/service-status/<int:customer_id>', methods=['GET'])
@jwt_required()
def get_service_status(customer_id):
    status = tenant_query(ServiceStatus).filter_by(customer_id=customer_id).order_by(ServiceStatus.last_updated.desc()).first()
    if not status:
        return jsonify({'message': 'No service status found'}), 404
    return jsonify({
        'id': status.id,
        'status': status.status,
        'last_updated': status.last_updated.strftime('%Y-%m-%d %H:%M:%S'),
        'notes': status.notes
    })

@app.route('/api/service-status/<int:customer_id>', methods=['POST'])
@jwt_required()
def update_service_status(customer_id):
    customer = tenant_query(Customer).filter_by(id=customer_id).first()
    if not customer:
        return jsonify({'message': 'Customer not found!'}), 404
    data = request.json
    status = new_for_tenant(
        ServiceStatus,
        customer_id=customer_id,
        status=data['status'],
        notes=data.get('notes', '')
    )
    db.session.add(status)
    db.session.commit()
    return jsonify({'message': 'Service status updated successfully'})

def _webpush_one(sub, payload_dict):
    """Send one push; prune the subscription when the push service says it's gone."""
    try:
        webpush(
            subscription_info=json.loads(sub.subscription_info),
            data=json.dumps(payload_dict),
            vapid_private_key=VAPID_PRIVATE_KEY,
            vapid_claims={"sub": f"mailto:{VAPID_CLAIM_EMAIL}"},
            # Never hang a caller on a slow push service (pywebpush defaults to
            # no timeout), and let the push service hold an undelivered
            # notification for a day instead of dropping it (default ttl=0).
            timeout=10,
            ttl=86400,
        )
        return True
    except Exception as e:
        print(f"Failed to send push to user {sub.user_id}:", e)
        if "410" in str(e) or "404" in str(e):
            db.session.delete(sub)
            db.session.commit()
        return False


def _user_has_any_role(user, roles):
    wanted = {r.lower() for r in roles}
    return bool(wanted & {r.strip().lower() for r in (user.role or '').split(',')})


def send_push_notification(payload_dict, tenant_id=None, roles=None, topic=None):
    """Push to a tenant's subscriptions. tenant_id defaults to the request's
    JWT tenant (so the webhook/scheduler, which have no JWT, pass it
    explicitly); roles limits to users holding any of them; topic limits to
    subscriptions that opted into it. Returns how many pushes went out."""
    if not VAPID_PRIVATE_KEY:
        print("Push notification failed: VAPID keys not configured.")
        return 0
    tid = tenant_id if tenant_id is not None else current_tenant_id()
    q = PushSubscription.query.filter_by(tenant_id=tid)
    if roles:
        user_ids = [u.id for u in User.query.filter_by(tenant_id=tid).all() if _user_has_any_role(u, roles)]
        if not user_ids:
            return 0
        q = q.filter(PushSubscription.user_id.in_(user_ids))
    sent = 0
    for sub in q.all():
        if topic and topic not in sub.topic_list():
            continue
        if _webpush_one(sub, payload_dict):
            sent += 1
    return sent


def _current_user():
    return User.query.filter_by(username=get_jwt_identity()).first()


def _my_subscription(user, endpoint):
    if not endpoint:
        return None
    for sub in tenant_query(PushSubscription).filter_by(user_id=user.id).all():
        if sub.endpoint() == endpoint:
            return sub
    return None


@app.route('/api/vapid-public-key', methods=['GET'])
def get_vapid_public_key():
    return jsonify({"public_key": VAPID_PUBLIC_KEY})


@app.route('/api/push-subscribe', methods=['POST'])
@jwt_required()
def push_subscribe():
    data = request.json or {}
    user = _current_user()
    if not user:
        return jsonify({"msg": "User not found"}), 404
    subscription = data.get('subscription') or {}
    existing = _my_subscription(user, subscription.get('endpoint'))
    if existing:
        existing.subscription_info = json.dumps(subscription)  # keys may rotate
    else:
        db.session.add(PushSubscription(user_id=user.id, subscription_info=json.dumps(subscription)))
    db.session.commit()
    return jsonify({"msg": "Subscribed successfully"}), 200


@app.route('/api/push-unsubscribe', methods=['POST'])
@jwt_required()
def push_unsubscribe():
    user = _current_user()
    sub = _my_subscription(user, (request.json or {}).get('endpoint')) if user else None
    if sub:
        db.session.delete(sub)
        db.session.commit()
    return jsonify({"msg": "Unsubscribed"}), 200


@app.route('/api/push-subscription/topics', methods=['GET', 'PUT'])
@jwt_required()
def push_subscription_topics():
    user = _current_user()
    if not user:
        return jsonify({"msg": "User not found"}), 404
    if request.method == 'GET':
        sub = _my_subscription(user, request.args.get('endpoint'))
        return jsonify({"subscribed": bool(sub), "topics": sub.topic_list() if sub else []})
    data = request.json or {}
    topics = data.get('topics')
    if not isinstance(topics, list) or any(t not in DEFAULT_PUSH_TOPICS for t in topics):
        return jsonify({"msg": f"topics must be a list drawn from {list(DEFAULT_PUSH_TOPICS)}"}), 400
    sub = _my_subscription(user, data.get('endpoint'))
    if not sub:
        return jsonify({"msg": "This device is not subscribed"}), 404
    sub.topics = json.dumps(topics)
    db.session.commit()
    return jsonify({"subscribed": True, "topics": sub.topic_list()})


@app.route('/api/push-test', methods=['POST'])
@jwt_required()
def push_test():
    user = _current_user()
    sub = _my_subscription(user, (request.json or {}).get('endpoint')) if user else None
    if not sub:
        return jsonify({"msg": "This device is not subscribed"}), 404
    if not VAPID_PRIVATE_KEY:
        return jsonify({"msg": "Push is not configured on the server"}), 503
    ok = _webpush_one(sub, {"title": "Test notification", "body": "Notifications are working on this device.",
                            "tag": "push-test", "url": "/?view=messaging"})
    return (jsonify({"msg": "Sent"}), 200) if ok else (jsonify({"msg": "Push service rejected the message"}), 502)


@app.route('/api/support-tickets', methods=['POST'])
@jwt_required()
def create_support_ticket():
    current_username = get_jwt_identity()
    user = User.query.filter_by(username=current_username).first()
    
    data = request.json
    # Ensure the referenced customer belongs to the caller's tenant (404 otherwise).
    tenant_query(Customer).filter_by(id=data['customer_id']).first_or_404()
    ticket = SupportTicket(
        customer_id=data['customer_id'],
        title=data['title'],
        description=data['description'],
        status='open',
        priority=data['priority']
    )
    db.session.add(ticket)
    db.session.flush() # flush to get ticket.id
    
    if user:
        log = TicketLog(
            ticket_id=ticket.id,
            user_id=user.id,
            action='created',
            details=f"Ticket created with priority {data['priority']}"
        )
        db.session.add(log)
    
    db.session.commit()
    
    # Trigger push notification
    try:
        payload = {
            "title": "New Support Ticket",
            "body": f"{data['title']} (Priority: {data['priority']})",
            "url": "/?view=service"
        }
        send_push_notification(payload, topic='tickets')
    except Exception as e:
        print("Push notification error:", e)

    return jsonify({'message': 'Support ticket created successfully', 'id': ticket.id})

@app.route('/api/support-tickets', methods=['GET'])
@jwt_required()
def get_support_tickets():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 100, type=int)
    status = request.args.get('status')
    priority = request.args.get('priority')
    
    query = tenant_query(SupportTicket).join(Customer).options(
        db.selectinload(SupportTicket.customer),
        db.joinedload(SupportTicket.logs).joinedload(TicketLog.user),
        db.joinedload(SupportTicket.in_progress_by),
        db.joinedload(SupportTicket.resolved_by),
    )
    if status:
        query = query.filter_by(status=status)
    if priority:
        query = query.filter_by(priority=priority)
    
    pagination = query.order_by(SupportTicket.created_at.desc()).paginate(page=page, per_page=per_page)
    return jsonify({
        'tickets': [{
            'id': t.id,
            'customer_id': t.customer_id,
            'customer_name': t.customer.name if t.customer else 'Unknown',
            'title': t.title,
            'description': t.description,
            'status': t.status,
            'priority': t.priority,
            'created_at': t.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            'updated_at': t.updated_at.strftime('%Y-%m-%d %H:%M:%S'),
            'resolved_at': t.resolved_at.strftime('%Y-%m-%d %H:%M:%S') if t.resolved_at else None,
            'in_progress_at': t.in_progress_at.strftime('%Y-%m-%d %H:%M:%S') if t.in_progress_at else None,
            'in_progress_by': t.in_progress_by.username if t.in_progress_by else None,
            'resolved_by': t.resolved_by.username if t.resolved_by else None,
            'logs': [{
                'id': log.id,
                'action': log.action,
                'details': log.details,
                'timestamp': log.timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                'username': log.user.username if log.user else 'Unknown'
            } for log in sorted(t.logs, key=lambda l: l.timestamp)]
        } for t in pagination.items],
        'total': pagination.total,
        'pages': pagination.pages,
        'current_page': page
    })

@app.route('/api/service-outages', methods=['POST'])
@jwt_required()
def create_service_outage():
    data = request.json
    outage = ServiceOutage(
        title=data['title'],
        description=data['description'],
        affected_areas=data['affected_areas'],
        start_time=datetime.strptime(data['start_time'], '%Y-%m-%d %H:%M:%S'),
        status='active'
    )
    db.session.add(outage)
    db.session.commit()
    return jsonify({'message': 'Service outage created successfully', 'id': outage.id})

@app.route('/api/service-outages', methods=['GET'])
@jwt_required()
def get_service_outages():
    status = request.args.get('status', 'all')
    query = tenant_query(ServiceOutage)
    if status != 'all':
        query = query.filter_by(status=status)
    outages = query.order_by(ServiceOutage.start_time.desc()).all()
    return jsonify([{
        'id': o.id,
        'title': o.title,
        'description': o.description,
        'affected_areas': o.affected_areas,
        'start_time': o.start_time.strftime('%Y-%m-%d %H:%M:%S') if o.start_time else None,
        'end_time': o.end_time.strftime('%Y-%m-%d %H:%M:%S') if o.end_time else None,
        'status': o.status
    } for o in outages])

@app.route('/api/support-tickets/<int:ticket_id>', methods=['PUT'])
@jwt_required()
def update_support_ticket(ticket_id):
    ticket = tenant_query(SupportTicket).filter_by(id=ticket_id).first()
    if not ticket:
        return jsonify({'message': 'Ticket not found'}), 404
    data = request.json
    current_username = get_jwt_identity()
    current_user = User.query.filter_by(username=current_username).first()

    logs_added = False

    if 'status' in data and data['status'] != ticket.status:
        old_status = ticket.status
        new_status = data['status']
        ticket.status = new_status
        if new_status == 'in_progress' and not ticket.in_progress_at:
            ticket.in_progress_at = datetime.utcnow()
            ticket.in_progress_by_id = current_user.id if current_user else None
        if new_status in ('resolved', 'closed'):
            if not ticket.resolved_at:
                ticket.resolved_at = datetime.utcnow()
            ticket.resolved_by_id = current_user.id if current_user else None
            
        if current_user:
            log = TicketLog(ticket_id=ticket.id, user_id=current_user.id, action='status_changed', details=f"Status changed from {old_status} to {new_status}")
            db.session.add(log)
            logs_added = True
            
    if 'priority' in data and data['priority'] != ticket.priority:
        old_priority = ticket.priority
        ticket.priority = data['priority']
        if current_user:
            log = TicketLog(ticket_id=ticket.id, user_id=current_user.id, action='priority_changed', details=f"Priority changed from {old_priority} to {data['priority']}")
            db.session.add(log)
            logs_added = True

    if 'title' in data and data['title'] != ticket.title:
        ticket.title = data['title']
    if 'description' in data and data['description'] != ticket.description:
        ticket.description = data['description']
        
    ticket.updated_at = datetime.utcnow()
    try:
        db.session.commit()
        return jsonify({'message': 'Ticket updated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/support-tickets/<int:ticket_id>', methods=['DELETE'])
@jwt_required()
def delete_support_ticket(ticket_id):
    ticket = tenant_query(SupportTicket).filter_by(id=ticket_id).first()
    if not ticket:
        return jsonify({'message': 'Ticket not found'}), 404
    db.session.delete(ticket)
    db.session.commit()
    return jsonify({'message': 'Ticket deleted successfully'})

@app.route('/api/support-tickets/bulk_delete', methods=['POST'])
@jwt_required()
def bulk_delete_support_tickets():
    """Delete a batch of support tickets in a single request (see bulk_delete_customers)."""
    ticket_ids = request.json.get('ticket_ids', []) if request.json else []
    if not ticket_ids:
        return jsonify({'message': 'ticket_ids is required.'}), 400

    tickets = tenant_query(SupportTicket).filter(SupportTicket.id.in_(ticket_ids)).all()
    found_ids = {t.id for t in tickets}

    succeeded = []
    failed = [{'id': tid, 'error': 'Ticket not found'} for tid in ticket_ids if tid not in found_ids]

    for ticket in tickets:
        try:
            db.session.delete(ticket)
            db.session.commit()
            succeeded.append(ticket.id)
        except Exception as e:
            db.session.rollback()
            failed.append({'id': ticket.id, 'error': str(e)})

    return jsonify({'succeeded': succeeded, 'failed': failed}), 200

@app.route('/api/service-outages/<int:outage_id>', methods=['PUT'])
@jwt_required()
def update_service_outage(outage_id):
    outage = tenant_query(ServiceOutage).filter_by(id=outage_id).first()
    if not outage:
        return jsonify({'message': 'Outage not found'}), 404
    data = request.json
    if 'status' in data:
        outage.status = data['status']
        if data['status'] == 'resolved' and not outage.end_time:
            outage.end_time = datetime.utcnow()
    if 'title' in data:
        outage.title = data['title']
    if 'description' in data:
        outage.description = data['description']
    if 'affected_areas' in data:
        outage.affected_areas = data['affected_areas']
    try:
        db.session.commit()
        return jsonify({'message': 'Outage updated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/service-statuses/<int:status_id>', methods=['PUT'])
@jwt_required()
def update_service_status_by_id(status_id):
    status_record = tenant_query(ServiceStatus).filter_by(id=status_id).first()
    if not status_record:
        return jsonify({'message': 'Status record not found'}), 404
    data = request.json
    if 'status' in data:
        status_record.status = data['status']
    if 'notes' in data:
        status_record.notes = data['notes']
    status_record.last_updated = datetime.utcnow()
    try:
        db.session.commit()
        return jsonify({'message': 'Service status updated successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/customer-feedback', methods=['POST'])
@jwt_required()
def submit_feedback():
    data = request.json
    customer = tenant_query(Customer).filter_by(id=data['customer_id']).first()
    if not customer:
        return jsonify({'message': 'Customer not found!'}), 404
    feedback = new_for_tenant(
        CustomerFeedback,
        customer_id=customer.id,
        rating=data['rating'],
        comment=data.get('comment', ''),
        category=data['category']
    )
    db.session.add(feedback)
    db.session.commit()
    return jsonify({'message': 'Feedback submitted successfully'})

@app.route('/api/payment-reminders', methods=['POST'])
@jwt_required()
@require_module('whatsapp')
def create_payment_reminder():
    data = request.json
    reminder = PaymentReminder(
        customer_id=data['customer_id'],
        payment_id=data['payment_id'],
        reminder_date=datetime.strptime(data['reminder_date'], '%Y-%m-%d %H:%M:%S'),
        status='pending'
    )
    db.session.add(reminder)
    db.session.commit()
    return jsonify({'message': 'Payment reminder created successfully'})

@app.route('/api/customers/<int:customer_id>/send-whatsapp-reminder', methods=['POST'])
@jwt_required()
@require_module('whatsapp')
def trigger_whatsapp_reminder(customer_id):
    customer = tenant_query(Customer).filter_by(id=customer_id).first()
    if not customer:
        return jsonify({'message': 'Customer not found'}), 404
    
    data = request.get_json(silent=True) or {}
    template_type = data.get('template_type', 'payment_reminder')
    if template_type not in ('payment_reminder', 'current_balance'):
        template_type = 'payment_reminder'
        
    context = {
        'balance': customer.balance,
        'expiry_date': customer.subscription_expiry_date.strftime('%Y-%m-%d') if customer.subscription_expiry_date else 'N/A'
    }
    
    try:
        send_whatsapp_message(customer, template_type, context)
        return jsonify({'message': f'WhatsApp {template_type.replace("_", " ")} triggered successfully'}), 200
    except Exception as e:
        return jsonify({'message': f'Failed to trigger WhatsApp message: {str(e)}'}), 500

def send_custom_wa_template(tenant_id, phone_raw, template_name, language=None,
                            body_params=None, header_url=None):
    """Send one Meta template to a raw phone number (marketing campaign to
    non-customers). Same result shape as send_whatsapp_message, plus
    message_id. Never raises."""
    try:
        phone = normalize_whatsapp_phone(phone_raw)
        if not phone:
            return {'success': False, 'status': 'Failed',
                    'error': 'Invalid phone number format (must contain digits)'}
        if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'whatsapp'):
            return {'success': False, 'status': 'Skipped', 'error': 'whatsapp module disabled'}
        settings = WhatsAppSettings.query.filter_by(tenant_id=tenant_id).first()
        if not (settings and settings.mode == 'api' and settings.access_token and settings.phone_number_id):
            logging.info(f'Simulated sending custom template [{template_name}] to {phone}')
            return {'success': True, 'status': 'Simulated / Sent',
                    'details': 'Sent in simulated/manual mode (no API credentials configured)'}
        if wa_connect.blocks_sends(settings):
            return {'success': False, 'status': 'Failed', 'error': wa_connect.NEEDS_ATTENTION_SEND_ERROR}

        api_version = settings.api_version or 'v19.0'
        url = f'https://graph.facebook.com/{api_version}/{settings.phone_number_id}/messages'
        headers = {'Authorization': f'Bearer {settings.access_token}', 'Content-Type': 'application/json'}
        template_dict = build_meta_template_payload(
            settings=settings,
            template_name=template_name,
            default_language=language or settings.template_language or 'en',
            user_body_params=[str(v) for v in (body_params or []) if str(v).strip()],
            user_header_params=(header_url or '').strip() or None,
        )
        payload = {'messaging_product': 'whatsapp', 'to': phone, 'type': 'template', 'template': template_dict}
        response = requests.post(url, json=payload, headers=headers, timeout=10)
        if response.ok:
            res_data = response.json()
            msg_id = res_data.get('messages', [{}])[0].get('id')
            logging.info(f'Custom Meta template [{template_name}] sent to {phone}: {res_data}')
            return {'success': True, 'status': 'Sent (Accepted by Meta)',
                    'details': f'Dispatched to Meta API queue (ID: {msg_id})', 'message_id': msg_id}
        err_json = {}
        try:
            err_json = response.json().get('error', {})
        except Exception:
            pass
        err_msg = err_json.get('message') or err_json.get('error_data', {}).get('details') or response.text
        logging.error(f'Meta API error sending to {phone}: {response.status_code} {response.text}')
        wa_connect.note_send_error(sys.modules[__name__], settings, err_json.get('code'), err_msg)
        return {'success': False, 'status': 'Failed', 'error': f'Meta API Error ({response.status_code}): {err_msg}'}
    except Exception as exc:
        logging.error(f"Error sending custom template to {phone_raw}: {exc}")
        return {'success': False, 'status': 'Failed', 'error': f'Network / Execution Error: {exc}'}


_BULK_EVENT_LABELS = {'outage': 'Outage', 'maintenance': 'Maintenance', 'feature': 'New feature', 'offer': 'Offer'}
_BULK_AUDIENCE_LABELS = {'all': 'all customers', 'active': 'active customers', 'expired': 'expired customers'}


def _messaging_admin():
    user = User.query.filter_by(username=get_jwt_identity()).first()
    return user if user and user.role == 'admin' else None


@app.route('/api/messages/bulk_send', methods=['POST'])
@jwt_required()
@require_module('whatsapp')
def send_bulk_messages():
    """Save a WhatsApp campaign and send it in the background. Returns at
    once (202) with the campaign id; progress and the per-number report live
    under /api/messages/campaigns."""
    user = _messaging_admin()
    if not user:
        return jsonify({'message': 'Access Denied'}), 403

    data = request.json or {}
    audience = data.get('audience', 'all')
    tenant_id = current_tenant_id()

    if audience == 'custom_list':
        custom_phones = data.get('custom_phones') or []
        custom_template = data.get('custom_template')
        if not custom_template:
            return jsonify({'message': 'Please select a Meta message template.'}), 400
        if not custom_phones:
            return jsonify({'message': 'No valid mobile numbers provided.'}), 400

        custom_variables = data.get('custom_variables') or []
        if not isinstance(custom_variables, list):
            custom_variables = []
        if not custom_variables and (data.get('variables') or {}).get('message'):
            custom_variables = [str(data['variables']['message'])]
        params = {
            'template': custom_template,
            'language': data.get('template_language') or 'en',
            'variables': [str(v) for v in custom_variables if str(v).strip()],
            'header_url': (data.get('header_url') or '').strip() or None,
        }
        recipients, seen = [], set()
        for raw in custom_phones:
            norm = normalize_whatsapp_phone(raw)
            key = norm or str(raw)
            if key in seen:
                continue  # never message the same number twice in one campaign
            seen.add(key)
            if norm:
                recipients.append({'phone': f'+{norm}', 'name': None})
            else:
                recipients.append({'phone': str(raw)[:40], 'name': None, 'status': 'failed',
                                   'error': 'Invalid phone number format (must contain digits)'})
        title = f'Template "{custom_template}" to {len(recipients)} numbers'
        kind = 'custom_list'
    else:
        event_type = data.get('event_type')
        if event_type not in _BULK_EVENT_LABELS:
            return jsonify({'message': 'Unknown notification type.'}), 400
        variables = data.get('variables') or {}
        exclude_resellers = bool(data.get('exclude_reseller_customers', False))
        target_sector = (data.get('sector') or '').strip()

        query = tenant_query(Customer).filter_by(whatsapp_notifications_enabled=True)
        if exclude_resellers:
            query = query.filter(Customer.reseller_id == None)
        if target_sector and event_type in ['outage', 'maintenance']:
            query = query.filter(Customer.sector == target_sector)
        if audience == 'active':
            query = query.filter_by(is_subscription_active=True)
        elif audience == 'expired':
            query = query.filter_by(is_subscription_active=False)
        customers = query.order_by(Customer.id).all()
        if not customers:
            return jsonify({'message': 'No customers match this audience.'}), 400

        params = {'event_type': event_type, 'variables': variables, 'audience': audience,
                  'sector': target_sector or None, 'exclude_reseller_customers': exclude_resellers}
        recipients = [{'customer_id': c.id, 'name': c.name or f'Customer #{c.id}',
                       'phone': f'+{c.phone}' if c.phone else None} for c in customers]
        where = f' in {target_sector}' if target_sector and event_type in ['outage', 'maintenance'] else ''
        title = f"{_BULK_EVENT_LABELS[event_type]} notice to {_BULK_AUDIENCE_LABELS.get(audience, audience)}{where}"
        kind = 'customers'

    appmod = sys.modules[__name__]
    campaign = wa_campaigns.create_campaign(appmod, tenant_id, kind, title, params,
                                            recipients, created_by=user.username)
    campaign_id, total = campaign.id, campaign.total
    wa_campaigns.start(appmod, campaign_id)
    return jsonify({
        'message': f'Campaign started: sending to {total} recipients in the background. '
                   f'You can close this page; the report is under Campaigns.',
        'campaign_id': campaign_id,
        'total': total,
    }), 202


def _tenant_campaign(campaign_id):
    return tenant_query(WhatsAppCampaign).filter_by(id=campaign_id).first()


@app.route('/api/messages/campaigns', methods=['GET'])
@jwt_required()
@require_module('whatsapp')
def list_whatsapp_campaigns():
    if not _messaging_admin():
        return jsonify({'message': 'Access Denied'}), 403
    appmod = sys.modules[__name__]
    # Opening the list also restarts any campaign whose sender died, so a
    # deploy mid-send recovers without waiting for the scheduled job.
    wa_campaigns.resume_stale(appmod, tenant_id=current_tenant_id())
    limit = min(max(request.args.get('limit', 50, type=int), 1), 200)
    offset = max(request.args.get('offset', 0, type=int), 0)
    q = tenant_query(WhatsAppCampaign).order_by(WhatsAppCampaign.id.desc())
    total = q.count()
    rows = q.offset(offset).limit(limit).all()
    c = wa_campaigns.counts(appmod, [r.id for r in rows])
    return jsonify({'total': total,
                    'campaigns': [wa_campaigns.campaign_dict(r, c[r.id]) for r in rows]}), 200


@app.route('/api/messages/campaigns/<int:campaign_id>', methods=['GET'])
@jwt_required()
@require_module('whatsapp')
def get_whatsapp_campaign(campaign_id):
    if not _messaging_admin():
        return jsonify({'message': 'Access Denied'}), 403
    campaign = _tenant_campaign(campaign_id)
    if not campaign:
        return jsonify({'message': 'Campaign not found'}), 404
    appmod = sys.modules[__name__]
    R = WhatsAppCampaignRecipient
    rq = R.query.filter_by(campaign_id=campaign.id)
    status_filter = request.args.get('status')
    if status_filter == 'pending':
        rq = rq.filter(R.status.in_(['pending', 'sending']))
    elif status_filter in ('sent', 'failed', 'skipped', 'cancelled'):
        rq = rq.filter(R.status == status_filter)
    elif status_filter == 'delivered':
        rq = rq.filter(R.delivery_status.in_(['delivered', 'read']))
    elif status_filter == 'read':
        rq = rq.filter(R.delivery_status == 'read')
    recipients = rq.order_by(R.id).all()
    out = wa_campaigns.campaign_dict(campaign, wa_campaigns.counts(appmod, [campaign.id])[campaign.id])
    out['recipients'] = [wa_campaigns.recipient_dict(r) for r in recipients]
    return jsonify(out), 200


@app.route('/api/messages/campaigns/<int:campaign_id>/retry_failed', methods=['POST'])
@jwt_required()
@require_module('whatsapp')
def retry_whatsapp_campaign_failed(campaign_id):
    if not _messaging_admin():
        return jsonify({'message': 'Access Denied'}), 403
    campaign = _tenant_campaign(campaign_id)
    if not campaign:
        return jsonify({'message': 'Campaign not found'}), 404
    if campaign.status in ('queued', 'running'):
        return jsonify({'message': 'This campaign is still sending. Retry once it finishes.'}), 409
    n = wa_campaigns.retry_failed(sys.modules[__name__], campaign)
    if not n:
        return jsonify({'message': 'No failed numbers to retry.'}), 400
    return jsonify({'message': f'Retrying {n} failed numbers in the background.', 'retried': n}), 202


@app.route('/api/messages/campaigns/<int:campaign_id>/cancel', methods=['POST'])
@jwt_required()
@require_module('whatsapp')
def cancel_whatsapp_campaign(campaign_id):
    if not _messaging_admin():
        return jsonify({'message': 'Access Denied'}), 403
    campaign = _tenant_campaign(campaign_id)
    if not campaign:
        return jsonify({'message': 'Campaign not found'}), 404
    if not wa_campaigns.cancel(sys.modules[__name__], campaign):
        return jsonify({'message': 'This campaign has already finished.'}), 409
    return jsonify({'message': 'Campaign stopped. Numbers already sent stay sent.'}), 200


@app.route('/api/messages/campaigns/<int:campaign_id>/export', methods=['GET'])
@jwt_required()
@require_module('whatsapp')
def export_whatsapp_campaign(campaign_id):
    if not _messaging_admin():
        return jsonify({'message': 'Access Denied'}), 403
    campaign = _tenant_campaign(campaign_id)
    if not campaign:
        return jsonify({'message': 'Campaign not found'}), 404
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['Name', 'Phone', 'Status', 'Delivery', 'Sent at (UTC)', 'Details'])
    for r in (WhatsAppCampaignRecipient.query.filter_by(campaign_id=campaign.id)
              .order_by(WhatsAppCampaignRecipient.id)):
        w.writerow([r.name or '', r.phone or '', r.status, r.delivery_status or '',
                    r.sent_at.strftime('%Y-%m-%d %H:%M:%S') if r.sent_at else '', r.error or ''])
    return Response(buf.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': f'attachment; filename=campaign-{campaign.id}.csv'})


@app.route('/api/whatsapp/webhook', methods=['GET', 'POST'])
def whatsapp_webhook():
    # Public endpoint (Meta calls it, no JWT). GET verification matches the incoming
    # token against ANY tenant's configured verify token; POST processing resolves the
    # owning tenant by the recipient phone_number_id. These are the only legitimate
    # cross-tenant queries in the app (documented in the Task 2.15 exit-gate allowlist).
    if request.method == 'GET':
        mode = request.args.get('hub.mode')
        token = request.args.get('hub.verify_token')
        challenge = request.args.get('hub.challenge')
        # Only a tenant's real, configured webhook_verify_token is accepted --
        # no universal hardcoded fallback. (Any tenant that never customized
        # this still has a per-tenant value in the DB via the column default;
        # there is no code-level bypass string anymore.)
        token_match = WhatsAppSettings.query.filter_by(webhook_verify_token=token).first() if token else None
        # The platform Meta app (Embedded Signup tenants) has one callback for
        # every tenant it serves, verified with the platform's own token.
        platform_match = bool(token and Config.META_WEBHOOK_VERIFY_TOKEN
                              and hmac.compare_digest(token, Config.META_WEBHOOK_VERIFY_TOKEN))
        if mode == 'subscribe' and (token_match or platform_match):
            logging.info("WhatsApp Webhook verified successfully by Meta!")
            return challenge, 200
        return 'Verification failed', 403

    if request.method == 'POST':
        raw_body = request.get_data()  # cached by Flask -- request.json below still works
        signature_header = request.headers.get('X-Hub-Signature-256', '')
        data = request.json or {}
        try:
            for entry in data.get('entry', []):
                for change in entry.get('changes', []):
                    val = change.get('value', {})

                    if change.get('field') == 'message_template_status_update':
                        waba_id = entry.get('id')
                        tpl_matches = WhatsAppSettings.query.filter_by(business_account_id=waba_id).all() if waba_id else []
                        tpl_settings = wa_connect.pick_routable(tpl_matches)
                        if not tpl_settings:
                            logging.warning(f"WhatsApp template status webhook: no tenant for business_account_id={waba_id}; skipping.")
                            continue
                        if len(tpl_matches) > 1:
                            logging.warning(f"WhatsApp template status webhook: {len(tpl_matches)} settings rows share business_account_id={waba_id} "
                                             f"(tenant_ids={[m.tenant_id for m in tpl_matches]}); using settings.id={tpl_settings.id} tenant_id={tpl_settings.tenant_id}.")
                        tpl_app_secret = wa_connect.wa_app_identity(tpl_settings)[1]
                        if not tpl_app_secret or not signature_header.startswith('sha256='):
                            logging.warning(f"WhatsApp template status webhook: missing app_secret/signature for tenant_id={tpl_settings.tenant_id}; rejecting.")
                            return jsonify({'error': 'Invalid signature'}), 401
                        tpl_expected_sig = hmac.new(tpl_app_secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
                        tpl_provided_sig = signature_header[len('sha256='):]
                        if not hmac.compare_digest(tpl_expected_sig, tpl_provided_sig):
                            logging.warning(f"WhatsApp template status webhook: signature mismatch for tenant_id={tpl_settings.tenant_id}; rejecting.")
                            return jsonify({'error': 'Invalid signature'}), 401

                        if not modules.is_enabled(db.session.get(Tenant, tpl_settings.tenant_id), 'whatsapp'):
                            logging.info(f"WhatsApp template status webhook: whatsapp module disabled for tenant_id={tpl_settings.tenant_id}; skipping.")
                            continue

                        tpl_name = val.get('message_template_name')
                        tpl_language = val.get('message_template_language')
                        tpl_new_status = val.get('event')
                        tpl_reason = val.get('reason')
                        # Meta explains a format problem in words next to the code.
                        tpl_info = val.get('rejection_info') or {}
                        tpl_reason = ' '.join(t for t in (tpl_info.get('reason'), tpl_info.get('recommendation')) if t) or tpl_reason
                        if tpl_new_status == 'REINSTATED':
                            tpl_new_status = 'APPROVED'
                        if tpl_name and tpl_new_status:
                            # Templates use "en_US"; this webhook writes "en-US".
                            tpl_row = WhatsAppTemplate.query.filter(
                                WhatsAppTemplate.tenant_id == tpl_settings.tenant_id, WhatsAppTemplate.name == tpl_name,
                                WhatsAppTemplate.language.in_([tpl_language, (tpl_language or '').replace('-', '_')])).first()
                            if tpl_row:
                                tpl_row.status = tpl_new_status
                                tpl_row.rejected_reason = tpl_reason[:500] if tpl_reason else tpl_reason
                                tpl_row.updated_at = datetime.utcnow()
                                wa_messages.apply_status(sys.modules[__name__], tpl_settings, tpl_row)
                                db.session.commit()
                                logging.info(f"WhatsApp template status webhook: tenant_id={tpl_settings.tenant_id} name={tpl_name} -> {tpl_new_status}")
                            else:
                                logging.warning(f"WhatsApp template status webhook: no local WhatsAppTemplate for tenant_id={tpl_settings.tenant_id} name={tpl_name} language={tpl_language}; skipping.")
                        continue

                    # Connection health from Meta (US4): routed by WABA id, never into
                    # the messages path below.
                    if change.get('field') in ('account_update', 'phone_number_quality_update'):
                        acct_waba = ((val.get('waba_info') or {}).get('waba_id')
                                     if change.get('field') == 'account_update' else None) or entry.get('id')
                        acct_rows = WhatsAppSettings.query.filter_by(business_account_id=str(acct_waba)).all() if acct_waba else []
                        acct_settings = wa_connect.pick_routable(acct_rows)
                        if not acct_settings:
                            logging.info(f"WhatsApp {change.get('field')}: no tenant for waba_id={acct_waba} "
                                         f"(event={val.get('event')}); skipping.")
                            continue
                        acct_secret = wa_connect.wa_app_identity(acct_settings)[1]
                        acct_sig = signature_header[len('sha256='):] if signature_header.startswith('sha256=') else ''
                        if not acct_secret or not acct_sig or not hmac.compare_digest(
                                hmac.new(acct_secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest(), acct_sig):
                            logging.warning(f"WhatsApp {change.get('field')}: bad signature for tenant_id={acct_settings.tenant_id}; rejecting.")
                            return jsonify({'error': 'Invalid signature'}), 401
                        _acct_appmod = sys.modules[__name__]
                        if change.get('field') == 'account_update':
                            wa_connect.handle_account_update(_acct_appmod, acct_settings, val)
                        else:
                            wa_connect.handle_quality_update(_acct_appmod, acct_settings, val)
                        db.session.commit()
                        continue

                    messages = val.get('messages', [])
                    contacts = val.get('contacts', [])

                    # Resolve the owning tenant from the recipient business phone number.
                    incoming_pnid = (val.get('metadata', {}) or {}).get('phone_number_id')
                    matches = WhatsAppSettings.query.filter_by(phone_number_id=incoming_pnid).all() if incoming_pnid else []
                    settings = wa_connect.pick_routable(matches)
                    if not settings:
                        logging.warning(f"WhatsApp webhook: no tenant for phone_number_id={incoming_pnid}; skipping.")
                        continue

                    # Verify this specific tenant's HMAC-SHA256 signature over the raw
                    # body BEFORE acting on anything in this change (ticket creation,
                    # message forwarding, auto-reply). Never trust the payload just
                    # because a phone_number_id happened to match a tenant -- reject
                    # the whole request rather than silently skipping this change.
                    wh_app_secret = wa_connect.wa_app_identity(settings)[1]
                    if not wh_app_secret or not signature_header.startswith('sha256='):
                        logging.warning(f"WhatsApp webhook: missing app_secret or signature header for tenant_id={settings.tenant_id}; rejecting.")
                        return jsonify({'error': 'Invalid signature'}), 401
                    expected_sig = hmac.new(
                        wh_app_secret.encode('utf-8'), raw_body, hashlib.sha256
                    ).hexdigest()
                    provided_sig = signature_header[len('sha256='):]
                    if not hmac.compare_digest(expected_sig, provided_sig):
                        logging.warning(f"WhatsApp webhook: signature mismatch for tenant_id={settings.tenant_id}; rejecting.")
                        return jsonify({'error': 'Invalid signature'}), 401

                    # Module gate: a tenant without the whatsapp module gets nothing
                    # processed, but Meta still receives 200 (it retries otherwise).
                    _wh_tenant = db.session.get(Tenant, settings.tenant_id)
                    if not modules.is_enabled(_wh_tenant, 'whatsapp'):
                        logging.info(f"WhatsApp webhook: whatsapp module disabled for tenant_id={settings.tenant_id}; skipping.")
                        continue
                    _ai_cs_on = modules.is_enabled(_wh_tenant, 'ai_cs')

                    if len(matches) > 1:
                        logging.warning(f"WhatsApp webhook: {len(matches)} settings rows share phone_number_id={incoming_pnid} "
                                         f"(tenant_ids={[m.tenant_id for m in matches]}); using settings.id={settings.id} tenant_id={settings.tenant_id}.")
                    logging.info(f"WhatsApp webhook: resolved settings.id={settings.id} tenant_id={settings.tenant_id} "
                                 f"forwarding_mobile={settings.forwarding_mobile!r} for phone_number_id={incoming_pnid}")
                    resolved_tenant_id = settings.tenant_id
                    _appmod = sys.modules[__name__]

                    # Coexistence: what the tenant typed in the WhatsApp Business app on
                    # their phone. Recorded as sender='phone' and never routed into the
                    # inbound / auto-reply / AI / ticket path below.
                    if change.get('field') == 'smb_message_echoes':
                        try:
                            _echo_media = whatsapp_inbox.record_phone_echoes(_appmod, resolved_tenant_id, val)
                            db.session.commit()
                        except Exception as ex_echo:
                            db.session.rollback()
                            logging.error(f"WhatsApp echo: could not record for tenant_id={resolved_tenant_id}: {ex_echo}")
                            _echo_media = []
                        for _echo_id in _echo_media:
                            if settings.access_token:
                                whatsapp_inbox.run_background(app, functools.partial(
                                    whatsapp_inbox.store_inbound_media, _appmod, _echo_id,
                                    settings.access_token, settings.api_version or 'v19.0'),
                                    pool=whatsapp_inbox.media_pool())
                        continue
                    # Chat history / contact sync is never requested (FR-014); ignore it if it arrives.
                    if change.get('field') in ('history', 'smb_app_state_sync'):
                        logging.debug(f"WhatsApp webhook: ignoring {change.get('field')} for tenant_id={resolved_tenant_id}")
                        continue

                    # Delivery/read/failure receipts for messages WE sent (e.g. the forwarded
                    # alert to forwarding_mobile). Meta reports these separately from inbound
                    # "messages" -- log them so a silent delivery failure is diagnosable.
                    for st in val.get('statuses', []):
                        st_status = st.get('status')
                        st_recipient = st.get('recipient_id')
                        if st_status == 'failed':
                            logging.warning(f"WhatsApp message to {st_recipient} FAILED: {st.get('errors', [])}")
                        else:
                            logging.info(f"WhatsApp message status update: to={st_recipient} status={st_status}")
                        try:
                            # Campaign report: delivered / read / not delivered.
                            if wa_campaigns.apply_status(_appmod, resolved_tenant_id, st):
                                db.session.commit()
                        except Exception as ex_cs:
                            db.session.rollback()
                            logging.warning(f"WhatsApp campaign: could not apply status {st.get('id')}: {ex_cs}")
                        try:
                            _st_msg, _st_flagged = whatsapp_inbox.apply_status(_appmod, resolved_tenant_id, st)
                            db.session.commit()
                            if _st_flagged is not None:
                                # Push off the request path: reload by id in the task's own session.
                                def _notify_status(conv_id=_st_flagged.id, appmod=_appmod):
                                    c = appmod.db.session.get(appmod.WhatsAppConversation, conv_id)
                                    if c is not None:
                                        whatsapp_inbox.notify_conversation(appmod, c)
                                whatsapp_inbox.run_background(app, _notify_status, pool=whatsapp_inbox.media_pool())
                        except Exception as ex_st:
                            db.session.rollback()
                            logging.warning(f"WhatsApp inbox: could not apply status {st.get('id')}: {ex_st}")

                    for msg in messages:
                        sender_phone = msg.get('from', '')
                        msg_type = msg.get('type', '')
                        wamid = msg.get('id')
                        try:
                            _is_dup = bool(wamid) and whatsapp_inbox.is_duplicate(_appmod, resolved_tenant_id, wamid)
                        except Exception as ex_dup:
                            db.session.rollback()
                            _is_dup = False
                            logging.warning(f"WhatsApp inbox: duplicate check failed for {wamid}; treating as new: {ex_dup}")
                        if _is_dup:
                            logging.info(f"WhatsApp webhook: duplicate delivery of {wamid}; skipping.")
                            continue
                        msg_text = ''
                        media_payload = None
                        
                        if msg_type == 'text':
                            msg_text = msg.get('text', {}).get('body', '')
                        elif msg_type == 'button':
                            msg_text = msg.get('button', {}).get('text', '[Button Reply]')
                        elif msg_type == 'interactive':
                            inter = msg.get('interactive', {})
                            if inter.get('type') == 'button_reply':
                                msg_text = inter.get('button_reply', {}).get('title', '[Interactive Button]')
                            elif inter.get('type') == 'list_reply':
                                msg_text = inter.get('list_reply', {}).get('title', '[List Reply]')
                        elif msg_type in ['audio', 'image', 'video', 'document', 'sticker', 'voice']:
                            media_type = 'audio' if msg_type == 'voice' else msg_type
                            media_obj = msg.get(msg_type, {})
                            media_id = media_obj.get('id')
                            caption = media_obj.get('caption', '')
                            filename = media_obj.get('filename', '')
                            
                            if media_id:
                                msg_text = f"[{msg_type.upper()} message received]" + (f": {caption}" if caption else "")
                                if media_type == 'audio':
                                    media_payload = {'type': 'audio', 'audio': {'id': media_id}}
                                elif media_type == 'image':
                                    media_payload = {'type': 'image', 'image': {'id': media_id, 'caption': f"From +{sender_phone}" + (f": {caption}" if caption else "")}}
                                elif media_type == 'video':
                                    media_payload = {'type': 'video', 'video': {'id': media_id, 'caption': f"From +{sender_phone}" + (f": {caption}" if caption else "")}}
                                elif media_type == 'document':
                                    media_payload = {'type': 'document', 'document': {'id': media_id, 'filename': filename or 'document.pdf', 'caption': f"From +{sender_phone}"}}
                                elif media_type == 'sticker':
                                    media_payload = {'type': 'sticker', 'sticker': {'id': media_id}}
                            else:
                                msg_text = f"[{msg_type.upper()} message received without media ID]"
                        else:
                            msg_text = f"[{msg_type} message received]"

                        if not msg_text or not sender_phone:
                            continue

                        # Identify customer name
                        cust_name = "Unknown Customer"
                        if contacts and isinstance(contacts, list):
                            cust_name = contacts[0].get('profile', {}).get('name', cust_name)
                        
                        cust_obj = Customer.query.filter_by(tenant_id=resolved_tenant_id).filter(Customer.phone.like(f"%{sender_phone[-8:]}%")).first()
                        if cust_obj:
                            cust_name = cust_obj.name or cust_name

                        is_forwarding_mobile_reply = bool(
                            settings and settings.forwarding_mobile and
                            normalize_whatsapp_phone(settings.forwarding_mobile) == sender_phone
                        )

                        # --- Admin inbox persistence (before the AI, so nothing is lost) ---
                        inbox_conv = inbox_msg = None
                        if not is_forwarding_mobile_reply:
                            try:
                                _profile = contacts[0].get('profile', {}).get('name') if contacts else None
                                inbox_conv = whatsapp_inbox.upsert_conversation(_appmod, resolved_tenant_id, sender_phone, _profile)
                                inbox_msg = whatsapp_inbox.record_inbound(
                                    _appmod, resolved_tenant_id, inbox_conv, whatsapp_inbox.parse_inbound(msg))
                                db.session.commit()
                            except Exception as ex_inbox:
                                db.session.rollback()
                                inbox_conv = inbox_msg = None
                                _race_dup = False
                                if isinstance(ex_inbox, IntegrityError) and wamid:
                                    try:
                                        _race_dup = whatsapp_inbox.is_duplicate(_appmod, resolved_tenant_id, wamid)
                                    except Exception:
                                        db.session.rollback()
                                if _race_dup:
                                    logging.info(f"WhatsApp webhook: duplicate delivery (race) of {wamid}; skipping.")
                                    continue
                                logging.error(f"WhatsApp inbox: could not persist inbound {wamid}: {ex_inbox}")
                        try:
                            if inbox_msg is not None and inbox_msg.wa_media_id and settings.access_token:
                                whatsapp_inbox.run_background(app, functools.partial(
                                    whatsapp_inbox.store_inbound_media, _appmod, inbox_msg.id,
                                    settings.access_token, settings.api_version or 'v19.0'),
                                    pool=whatsapp_inbox.media_pool())
                        except Exception as ex_media:
                            db.session.rollback()
                            logging.warning(f"WhatsApp inbox: could not schedule media download for {wamid}: {ex_media}")

                        # NOTE: Raw per-message forwarding to forwarding_mobile has been removed.
                        # Notifications are sent exclusively via the approved 'customer_reply_alert'
                        # WhatsApp template and only when the ElevenLabs agent calls escalate_to_human().
                        # Sending plain messages to forwarding_mobile causes error 131047 when the
                        # 24h customer-initiated session window has lapsed.

                        # 2. Check if CS Agent is active for this tenant
                        cs_agent_active = False
                        if settings and settings.access_token and settings.phone_number_id:
                            cs_settings = CSAgentSettings.query.filter_by(tenant_id=resolved_tenant_id).first()
                            if cs_settings is None or cs_settings.is_active:
                                cs_agent_active = True

                        ai_will_run = bool(cs_agent_active and _ai_cs_on and getattr(settings, 'auto_reply_enabled', True))
                        if ai_will_run and msg_type not in (
                            'text', 'audio', 'voice', 'image', 'video', 'document', 'location', 'interactive', 'button'
                        ):
                            continue
                        ai_paused = False
                        if inbox_conv is not None:
                            try:
                                whatsapp_inbox.maybe_auto_resume(inbox_conv)
                                ai_paused = bool(inbox_conv.ai_paused)
                                reason = whatsapp_inbox.inbound_attention_reason(
                                    ai_paused=ai_paused, ai_will_run=ai_will_run,
                                    has_customer=cust_obj is not None,
                                    msg_type=inbox_msg.msg_type if inbox_msg is not None else 'text')
                                if reason:
                                    whatsapp_inbox.flag_attention(inbox_conv, reason)
                                db.session.commit()
                                if inbox_conv.needs_attention:
                                    # Push off the request path (and before the AI is spawned):
                                    # reload by id in the task's own session.
                                    def _notify_inbound(conv_id=inbox_conv.id, appmod=_appmod):
                                        c = appmod.db.session.get(appmod.WhatsAppConversation, conv_id)
                                        if c is not None:
                                            whatsapp_inbox.notify_conversation(appmod, c)
                                    whatsapp_inbox.run_background(app, _notify_inbound, pool=whatsapp_inbox.media_pool())
                            except Exception as ex_flag:
                                db.session.rollback()
                                logging.error(f"WhatsApp inbox: could not flag conversation for {wamid}: {ex_flag}")

                        tenant_el_key = None
                        if msg_type in ('audio', 'voice') and media_payload and settings.access_token:
                            cs_stgs = CSAgentSettings.query.filter_by(tenant_id=resolved_tenant_id).first()
                            tenant_el_key = cs_stgs.elevenlabs_api_key if cs_stgs else None

                        # Capture primitives for transcription in the task's own session.
                        def _transcribe_voice(
                            text=msg_text, audio_id=(media_payload or {}).get('audio', {}).get('id'),
                            access_token=settings.access_token, api_version=settings.api_version or 'v19.0',
                            api_key=tenant_el_key,
                            message_id=inbox_msg.id if inbox_msg is not None else None,
                            is_voice=msg_type in ('audio', 'voice'), appmod=_appmod
                        ):
                            if not is_voice or not audio_id or not access_token:
                                return text
                            try:
                                transcript = cs_agent_tools.handle_whatsapp_audio_transcription(
                                    access_token, audio_id, api_version=api_version, api_key=api_key)
                                if transcript:
                                    text = f"[رسالة صوتية]: {transcript}"
                                    if message_id is not None:
                                        try:
                                            message = appmod.db.session.get(appmod.WhatsAppMessage, message_id)
                                            if message is not None:
                                                message.transcript = transcript
                                                appmod.db.session.commit()
                                        except Exception:
                                            appmod.db.session.rollback()
                                            logging.exception("WhatsApp inbox: could not save transcript")
                            except Exception:
                                logging.exception("Error transcribing WhatsApp voice note")
                            return text

                        if not (ai_will_run and not is_forwarding_mobile_reply and not ai_paused):
                            msg_text = _transcribe_voice()
                        logging.info(f"Incoming WhatsApp reply from {cust_name} (+{sender_phone}): {msg_text}")

                        ticket = None
                        if ai_will_run and not is_forwarding_mobile_reply and not ai_paused:
                            # 3a. CS AI Agent handles the message autonomously.
                            # IMPORTANT: spawn as a background greenlet so the webhook returns 200 OK
                            # immediately. WhatsApp retries the webhook if it doesn't get a 200 within
                            # ~20 seconds — causing the same message to be processed multiple times.
                            # We wrap in a closure that pushes an app context, because gevent greenlets
                            # run outside Flask's request context and DB queries would fail otherwise.
                            try:
                                _flask_app = app  # capture the Flask app object for the closure
                                _appmod = sys.modules[__name__]
                                _tenant_id = resolved_tenant_id
                                _sender = sender_phone
                                # Primitives only: the greenlet runs in its own app context
                                # (own session) after this request's session is removed, so
                                # ORM objects from here would be expired + detached there.
                                _customer_id = cust_obj.id if cust_obj else None
                                _text = msg_text
                                _is_voice = bool(msg_type in ['audio', 'voice'])
                                _settings_id = settings.id
                                _inbox_message_id = inbox_msg.id if inbox_msg is not None else None

                                def _run_ai_reply(
                                    appmod=_appmod, tenant_id=_tenant_id, sender=_sender,
                                    customer_id=_customer_id, text=_text, is_voice=_is_voice,
                                    settings_id=_settings_id, inbox_message_id=_inbox_message_id,
                                    transcribe_voice=_transcribe_voice
                                ):
                                    try:
                                        text = transcribe_voice()
                                        stgs = appmod.db.session.get(appmod.WhatsAppSettings, settings_id)
                                        cust = (appmod.db.session.get(appmod.Customer, customer_id)
                                                if customer_id is not None else None)
                                        result = cs_agent_tools.handle_whatsapp_cs_ai_reply(
                                            appmod=appmod, tenant_id=tenant_id, sender_phone=sender,
                                            customer=cust, incoming_text=text, is_voice=is_voice,
                                            settings=stgs, ticket=None,
                                            current_message_id=inbox_message_id)
                                    except Exception:
                                        logging.exception("CS AI reply crashed")
                                        appmod.db.session.rollback()
                                        result = None
                                    whatsapp_inbox.after_ai_reply(appmod, tenant_id, sender, result)

                                # Bounded pool (see AI_REPLY_GREENLET_POOL); run_background pushes the
                                # app context the greenlet needs, or runs inline under tests.
                                whatsapp_inbox.run_background(_flask_app, _run_ai_reply, pool=AI_REPLY_GREENLET_POOL)
                            except Exception as ex_ai:
                                logging.error(f"Error spawning CS AI reply greenlet: {ex_ai}")
                        elif not is_forwarding_mobile_reply and not ai_paused:
                            # 3b. CS Agent is inactive/disabled: create support ticket for human staff follow-up
                            if cust_obj:
                                try:
                                    ticket = SupportTicket(
                                        tenant_id=resolved_tenant_id,
                                        customer_id=cust_obj.id,
                                        title=f"WhatsApp Reply from {cust_name} (+{sender_phone})",
                                        description=f"Incoming WhatsApp message:\n\n{msg_text}\n\n[Received via Meta Cloud API Webhook at {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')} UTC]",
                                        status='open',
                                        priority='medium',
                                        created_at=datetime.utcnow(),
                                        updated_at=datetime.utcnow()
                                    )
                                    db.session.add(ticket)
                                    db.session.commit()
                                    logging.info(f"Created support ticket #{ticket.id} for WhatsApp reply from {cust_name} (CS Agent inactive).")
                                except Exception as ex_t:
                                    db.session.rollback()
                                    logging.error(f"Failed to create support ticket for WhatsApp reply: {ex_t}")

                            # Fallback to standard static canned reply if auto-reply enabled
                            if settings and settings.access_token and settings.phone_number_id and getattr(settings, 'auto_reply_enabled', True):
                                recent_tickets_count = 0
                                if cust_obj:
                                    recent_tickets_count = SupportTicket.query.filter_by(tenant_id=resolved_tenant_id).filter(
                                        SupportTicket.customer_id == cust_obj.id,
                                        SupportTicket.created_at >= datetime.utcnow() - timedelta(minutes=15)
                                    ).count()
                                
                                if recent_tickets_count <= 1:
                                    reply_text = getattr(settings, 'auto_reply_message', None) or (
                                        "your message will be redirected to customer services team, they will respond in minutes, thank you.\n\n"
                                        "سيتم تحويل رسالتك الى قسم خدمة الزبائن, يقومون بالرد خلال دقائق, شكرا لكم"
                                    )
                                    def _send_canned_reply(
                                        settings_id=settings.id, tenant_id=resolved_tenant_id,
                                        conv_id=inbox_conv.id if inbox_conv is not None else None,
                                        sender=sender_phone, reply_text=reply_text, appmod=_appmod
                                    ):
                                        stgs = appmod.db.session.get(appmod.WhatsAppSettings, settings_id)
                                        conv = (appmod.db.session.get(appmod.WhatsAppConversation, conv_id)
                                                if conv_id is not None else None)
                                        if stgs is None or stgs.tenant_id != tenant_id:
                                            return
                                        if conv is not None and conv.tenant_id != tenant_id:
                                            return
                                        api_version = stgs.api_version or 'v19.0'
                                        url_reply = f'https://graph.facebook.com/{api_version}/{stgs.phone_number_id}/messages'
                                        headers_reply = {
                                            'Authorization': f'Bearer {stgs.access_token}',
                                            'Content-Type': 'application/json',
                                        }
                                        payload_reply = {
                                            'messaging_product': 'whatsapp',
                                            'to': sender,
                                            'type': 'text',
                                            'text': {'body': reply_text}
                                        }
                                        try:
                                            res_rep = requests.post(url_reply, json=payload_reply, headers=headers_reply, timeout=10)
                                            if res_rep.ok:
                                                logging.info(f"Sent fallback canned reply to +{sender}.")
                                                if conv is not None:
                                                    try:
                                                        _w = ((res_rep.json() or {}).get('messages') or [{}])[0].get('id')
                                                        appmod.db.session.refresh(conv)
                                                        whatsapp_inbox.record_outbound(
                                                            appmod, conv, sender='system', msg_type='text',
                                                            text=reply_text, wa_message_id=_w)
                                                        appmod.db.session.commit()
                                                    except Exception as ex_rec:
                                                        appmod.db.session.rollback()
                                                        logging.warning(f"WhatsApp inbox: could not record canned reply: {ex_rec}")
                                            else:
                                                logging.warning(f"Could not send fallback canned reply to +{sender}: {res_rep.text}")
                                        except Exception as ex_rep:
                                            logging.error(f"Error sending fallback canned reply: {ex_rep}")

                                    whatsapp_inbox.run_background(
                                        app, _send_canned_reply, pool=whatsapp_inbox.media_pool())

        except Exception as e:
            logging.error(f"Error processing WhatsApp webhook: {e}")
            traceback.print_exc()

        return jsonify({'status': 'ok'}), 200

import whatsapp_inbox_routes
whatsapp_inbox_routes.register_inbox_routes(app, sys.modules[__name__])

import wa_connect_routes
wa_connect_routes.register_wa_connect_routes(app, sys.modules[__name__])
import upstream_costs_routes
upstream_costs_routes.register_upstream_costs_routes(app, sys.modules[__name__])
wa_messages.register_wa_message_routes(app, sys.modules[__name__])

import customer_import
customer_import.register_customer_import_routes(app, sys.modules[__name__])

import mcp_oauth
mcp_oauth.register_mcp_oauth_routes(app, sys.modules[__name__])
import mcp_server
mcp_server.register_mcp_routes(app, sys.modules[__name__])
import mcp_tools  # noqa: F401 -- registers the MCP connector's tools
import mcp_write_tools  # noqa: F401 -- registers the MCP connector's write tools

import onprem
onprem.register(app, sys.modules[__name__])

import license_server_routes
license_server_routes.register(app, sys.modules[__name__])

import release_routes
release_routes.register(app, sys.modules[__name__])

@app.route('/api/reports/revenue', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_revenue_report():
    try:
        start_date_str = request.args.get('start_date')
        end_date_str = request.args.get('end_date')

        # The one shared definition of customer income (see
        # _customer_income_by_month): counted when paid, whole business-local
        # days from start to end inclusive.
        start_day, end_day = _report_days(start_date_str, end_date_str)
        is_refund = Payment.is_refund.is_(True)
        groups = (_customer_income_query(start_day, end_day)
                  .outerjoin(Payment.customer)
                  .outerjoin(Customer.subscription_plan)
                  .with_entities(
                      SubscriptionPlan.name,
                      func.sum(_signed_payment_amount()).label('net'),
                      func.sum(db.case((is_refund, Payment.amount))).label('refunds'),
                      func.count(db.case((Payment.is_refund.isnot(True), 1))).label('payments'),
                  )
                  .group_by(SubscriptionPlan.name)
                  .all())

        # Rows without a linked plan still contribute to the overall totals.
        total_revenue = sum(row.net for row in groups)
        refund_total = sum(row.refunds for row in groups if row.refunds is not None)
        plan_revenue = {row.name: row.net for row in groups if row.name is not None}

        return jsonify({
            'total_revenue': total_revenue,
            'refund_total': refund_total,
            'plan_revenue': plan_revenue,
            'payment_count': sum(row.payments for row in groups)
        })
    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 400

@app.route('/api/reports/overdue', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_overdue_payments():
    days_overdue = request.args.get('days', 30, type=int)
    cutoff_date = datetime.utcnow() - timedelta(days=days_overdue)
    
    overdue_payments = tenant_query(Payment).filter(
        Payment.paid == False,
        Payment.date <= cutoff_date
    ).options(db.joinedload(Payment.customer)).all()

    return jsonify([{
        'id': p.id,
        'customer_id': p.customer_id,
        'customer_name': p.customer.name,
        'amount': p.amount,
        'date': p.date.strftime('%Y-%m-%d'),
        'days_overdue': (datetime.utcnow() - p.date).days
    } for p in overdue_payments])


class _ActionError(Exception):
    """Raised by shared per-item action helpers to carry an HTTP status code
    alongside the message, so the single-item route can preserve its exact
    original response while the bulk route just records the message."""
    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


def _renew_subscription_core(customer, notify_later=None):
    """Renew one customer's subscription: extend expiry, bill (reseller credit
    or new pending payment), and notify. Raises _ActionError for a missing
    plan or unrecognized billing cycle. Caller commits are handled inside
    (mirrors the original function's commit points) since WhatsApp sends must
    happen after the billing commit.

    When notify_later is provided, append one callback for the committed
    renewal. Its senders capture only plain values for the background task."""
    def _notify(send):
        if notify_later is not None:
            notify_later.append(send)
        else:
            send()

    subscription_plan = tenant_query(SubscriptionPlan).filter_by(id=customer.subscription_plan_id).first()
    if not subscription_plan:
        raise _ActionError('Subscription plan not found for this customer!', 404)
    today = datetime.utcnow()
    current_expiry_date = customer.subscription_expiry_date
    renewal_basis_date = current_expiry_date if current_expiry_date and current_expiry_date > today else today

    if subscription_plan.billing_cycle == 'monthly':
        if current_expiry_date:
            day = current_expiry_date.day
            next_month = renewal_basis_date + relativedelta(months=1)
            last_day_of_next_month = calendar.monthrange(next_month.year, next_month.month)[1]
            day = min(day, last_day_of_next_month)
            new_expiry_date = next_month.replace(day=day)
        else:
            new_expiry_date = renewal_basis_date + relativedelta(months=1)
    elif subscription_plan.billing_cycle == 'yearly':
        new_expiry_date = renewal_basis_date + relativedelta(years=1)
    else:
        raise _ActionError('Unrecognized billing cycle for subscription plan.', 400)

    customer.subscription_expiry_date = new_expiry_date
    customer.is_subscription_active = True

    renewal_amount = subscription_plan.price - customer.discount
    if renewal_amount < 0:
        renewal_amount = 0.0

    already_billed = (
        has_pending_reseller_charge(customer.id, new_expiry_date, customer.tenant_id) if customer.reseller_id
        else has_pending_payment(customer.id, new_expiry_date, customer.tenant_id)
    )
    if renewal_amount > 0 and not already_billed:
        if customer.reseller_id:
            reseller = tenant_query(Reseller).filter_by(id=customer.reseller_id).first()
            if reseller:
                reseller.balance += renewal_amount
                reseller_payment = ResellerPayment(
                    reseller_id=reseller.id,
                    customer_id=customer.id,
                    amount=renewal_amount,
                    type='credit_added',
                    date=new_expiry_date,
                    description=f'Renewal for customer {customer.name}'
                )
                db.session.add(reseller_payment)
                db.session.commit()

                r_tenant_id, r_phone, r_id, r_name = reseller.tenant_id, reseller.phone, reseller.id, reseller.name
                r_balance, c_name, amount = reseller.balance, customer.name, renewal_amount

                def _send_reseller():
                    send_reseller_whatsapp(
                        r_tenant_id, r_id, r_name, r_phone, 'reseller_customer_renewed',
                        {'amount': amount, 'balance': r_balance, 'customer_name': c_name})
                _notify(_send_reseller)
        else:
            new_payment = Payment(
                customer_id=customer.id,
                amount=renewal_amount,
                paid=False,
                date=current_expiry_date,
                pre_payment=False
            )
            pending_notifications = []
            db.session.add(new_payment)
            _maybe_create_customer_payment_link(new_payment, customer, notify_later=pending_notifications)

            customer.balance -= renewal_amount
            apply_customer_balance_to_unpaid_payments(customer, notify_later=pending_notifications)
            db.session.commit()

            pending_notifications.append(_customer_whatsapp_sender(
                customer, 'subscription_renewed', {'expiry_date': new_expiry_date.strftime('%Y-%m-%d')}))

            def _send_customer():
                for send in pending_notifications:
                    send()

            _notify(_send_customer)
    else:
        db.session.commit()

    return {
        'message': 'Subscription renewed successfully!',
        'customer_id': customer.id,
        'new_expiry_date': new_expiry_date.strftime('%Y-%m-%d'),
        'renewal_payment_amount': float(renewal_amount),
        'customer_new_balance': float(customer.balance),
        'reseller_billed': True if customer.reseller_id else False
    }


@app.route('/api/customers/<int:customer_id>/renew_subscription', methods=['POST'])
@jwt_required()
@subscription_desk_required()
@no_double_submit
def renew_subscription(customer_id):
    try:
        customer = tenant_query(Customer).filter_by(id=customer_id).first()
        if not customer:
            return jsonify({'message': 'Customer not found!'}), 404

        pending_notifications = []
        result = _renew_subscription_core(customer, notify_later=pending_notifications)
        _dispatch_customer_notifications(pending_notifications)
        return jsonify(result), 200
    except _ActionError as e:
        db.session.rollback()
        return jsonify({'message': str(e)}), e.status_code
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({'error': f"Error renewing subscription: {str(e)}"}), 500


@app.route('/api/customers/bulk_renew_subscription', methods=['POST'])
@jwt_required()
@subscription_desk_required()
@no_double_submit
def bulk_renew_subscriptions():
    """Renew a batch of customer subscriptions in a single request instead of
    one HTTP round trip per row."""
    customer_ids = request.json.get('customer_ids', []) if request.json else []
    if not customer_ids:
        return jsonify({'message': 'customer_ids is required.'}), 400

    customers = tenant_query(Customer).filter(Customer.id.in_(customer_ids)).all()
    found_ids = {c.id for c in customers}

    succeeded = []
    failed = [{'id': cid, 'error': 'Customer not found'} for cid in customer_ids if cid not in found_ids]
    pending_notifications = []

    for customer in customers:
        try:
            result = _renew_subscription_core(customer, notify_later=pending_notifications)
            succeeded.append(result)
        except _ActionError as e:
            db.session.rollback()
            failed.append({'id': customer.id, 'error': str(e)})
        except Exception as e:
            db.session.rollback()
            traceback.print_exc()
            failed.append({'id': customer.id, 'error': str(e)})

    _dispatch_customer_notifications(pending_notifications)

    return jsonify({'succeeded': succeeded, 'failed': failed,
                    'notifications_queued': len(pending_notifications)}), 200

# --- SECTOR ENDPOINTS ---

@app.route('/api/sectors', methods=['GET'])
@jwt_required()
def get_sectors():
    sectors = tenant_query(Sector).all()
    return jsonify([s.to_dict() for s in sectors]), 200

@app.route('/api/sectors', methods=['POST'])
@jwt_required()
def add_sector():
    data = request.json
    if not data or 'name' not in data or not data['name'].strip():
        return jsonify({'error': 'Sector name is required.'}), 400
    
    existing = tenant_query(Sector).filter_by(name=data['name'].strip()).first()
    if existing:
        return jsonify({'error': 'Sector already exists.'}), 400

    new_sector = Sector(name=data['name'].strip())
    db.session.add(new_sector)
    db.session.commit()
    return jsonify({'message': 'Sector added successfully!', 'sector': new_sector.to_dict()}), 201

@app.route('/api/sectors/<int:id>', methods=['PUT'])
@jwt_required()
def edit_sector(id):
    sector = tenant_query(Sector).filter_by(id=id).first()
    if not sector:
        return jsonify({'error': 'Sector not found.'}), 404
    
    data = request.json
    if not data or 'name' not in data or not data['name'].strip():
        return jsonify({'error': 'Sector name is required.'}), 400

    new_name = data['name'].strip()
    existing = tenant_query(Sector).filter(Sector.name == new_name, Sector.id != id).first()
    if existing:
        return jsonify({'error': 'Another sector with this name already exists.'}), 400
        
    sector.name = new_name
    db.session.commit()
    return jsonify({'message': 'Sector updated successfully!', 'sector': sector.to_dict()}), 200

@app.route('/api/sectors/<int:id>', methods=['DELETE'])
@jwt_required()
def delete_sector(id):
    sector = tenant_query(Sector).filter_by(id=id).first()
    if not sector:
        return jsonify({'error': 'Sector not found.'}), 404
        
    # Optional: check if any customer uses this sector name before deleting? 
    # For now just delete the definition. Customers will keep the string value.
    db.session.delete(sector)
    db.session.commit()
    return jsonify({'message': 'Sector deleted successfully!'}), 200

@app.route('/api/expense_categories', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_expense_categories():
    categories = tenant_query(ExpenseCategory).order_by(ExpenseCategory.name).all()
    return jsonify([c.to_dict() for c in categories])

@app.route('/api/expense_categories', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
def add_expense_category():
    data = request.json
    if not data or 'name' not in data or not data['name'].strip():
        return jsonify({'error': 'Category name is required.'}), 400
    try:
        new_category = ExpenseCategory(name=data['name'].strip())
        db.session.add(new_category)
        db.session.commit()
        return jsonify(new_category.to_dict()), 201
    except IntegrityError:
        db.session.rollback()
        return jsonify({'error': 'This category already exists.'}), 409
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/expense_categories/<int:category_id>', methods=['PUT'])
@jwt_required()
@admin_or_finance_required()
def update_expense_category(category_id):
    data = request.json
    category = tenant_query(ExpenseCategory).filter_by(id=category_id).first()
    if not category:
        return jsonify({'message': 'Category not found!'}), 404
    if 'name' not in data or not data['name'].strip():
        return jsonify({'error': 'Category name is required.'}), 400
    try:
        category.name = data['name'].strip()
        db.session.commit()
        return jsonify(category.to_dict()), 200
    except IntegrityError:
        db.session.rollback()
        return jsonify({'error': 'This category name already exists.'}), 409
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/expense_categories/<int:category_id>', methods=['DELETE'])
@jwt_required()
@admin_or_finance_required()
def delete_expense_category(category_id):
    category = tenant_query(ExpenseCategory).filter_by(id=category_id).first()
    if not category:
        return jsonify({'message': 'Category not found!'}), 404
    # Check if any expenses are using this category
    if category.expenses:
        return jsonify({'error': 'Cannot delete category as it is currently in use by expenses.'}), 400
    try:
        db.session.delete(category)
        db.session.commit()
        return jsonify({'message': 'Category deleted successfully!'}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500



@app.route('/api/expenses', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_expenses():
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')

    query = tenant_query(Expense)

    # Apply date filters if provided
    if start_date:
        query = query.filter(Expense.date >= start_date)
    if end_date:
        query = query.filter(Expense.date <= end_date)

    expenses = query.order_by(Expense.date.desc()).all()
    result = [dict(e.to_dict(), source='manual') for e in expenses]

    # Supplier cash payments never become Expense rows (tracked in their own
    # SupplierPayment ledger), which made them invisible here even though
    # they're real money out the door. Folded in as read-only entries under a
    # synthetic category so this page is a complete picture of cash outflows,
    # not just manually-logged ones.
    sp_query = tenant_query(SupplierPayment)
    if start_date:
        sp_query = sp_query.filter(SupplierPayment.payment_date >= start_date)
    if end_date:
        sp_query = sp_query.filter(SupplierPayment.payment_date <= end_date)
    for sp in sp_query.order_by(SupplierPayment.payment_date.desc()).all():
        supplier_name = sp.supplier.name if sp.supplier else 'Unknown supplier'
        result.append({
            'id': f'supplier_payment-{sp.id}',
            'category': 'Supplier Payments',
            'supplier_name': supplier_name,
            'supplier_id': sp.supplier_id,
            'is_credit': False,
            'amount': float(sp.amount),
            'description': sp.reference_note or f'Payment to {supplier_name}',
            'date': sp.payment_date.strftime('%Y-%m-%d'),
            'source': 'supplier_payment'
        })

    # Legacy payroll payments recorded before payments moved to the Expense
    # table (see record_employee_payment) -- kept read-only so historical data
    # doesn't vanish from this page. New payroll payments arrive as ordinary
    # (editable) rows in the `expenses` query above, category "Payroll".
    sal_query = tenant_query(SalaryPayment)
    if start_date:
        sal_query = sal_query.filter(SalaryPayment.payment_date >= start_date)
    if end_date:
        sal_query = sal_query.filter(SalaryPayment.payment_date <= end_date)
    for sal in sal_query.order_by(SalaryPayment.payment_date.desc()).all():
        employee_name = sal.employee.name if sal.employee else 'Unknown employee'
        label = 'Advance' if sal.is_advance else 'Salary'
        result.append({
            'id': f'salary_payment-{sal.id}',
            'category': 'Payroll',
            'supplier_name': None,
            'supplier_id': None,
            'employee_name': employee_name,
            'employee_id': sal.employee_id,
            'is_credit': False,
            'amount': float(sal.amount),
            'description': sal.note or f'{label} paid to {employee_name}',
            'date': sal.payment_date.strftime('%Y-%m-%d'),
            'source': 'payroll_legacy'
        })

    result.sort(key=lambda r: r['date'], reverse=True)
    return jsonify(result)

@app.route('/api/expenses', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@no_double_submit
def add_expense():
    try:
        data = request.json
        # Find the category by name to get its ID
        category = tenant_query(ExpenseCategory).filter_by(name=data['category']).first()
        if not category:
            return jsonify({'error': f"Category '{data['category']}' not found."}), 400

        raw_supplier_id = data.get('supplier_id')
        supplier_id = int(raw_supplier_id) if raw_supplier_id not in (None, '') else None

        raw_employee_id = data.get('employee_id')
        employee_id = int(raw_employee_id) if raw_employee_id not in (None, '') else None
        employee = None
        if employee_id:
            employee = tenant_query(Employee).filter_by(id=employee_id).first()
            if not employee:
                return jsonify({'error': 'Employee not found.'}), 400

        amount = _parse_positive_amount(data['amount'], 'Amount')
        description = data.get('description') or ''
        if employee and not description:
            description = f'Salary paid to {employee.name}'

        expense_date = datetime.strptime(data['date'], '%Y-%m-%d')
        closed = _assert_day_open(_cal_day(expense_date))
        if closed:
            return closed

        new_expense = Expense(
            category_id=category.id,
            amount=amount,
            description=description,
            date=expense_date,
            # A payroll expense is a real cash payment, never a credit purchase.
            is_credit=data.get('is_credit', False) if not employee else False,
            supplier_id=supplier_id if not employee else None,
            employee_id=employee_id,
            paid_via=_paid_via(data),
        )
        db.session.add(new_expense)

        # Update supplier balance if it's a credit expense
        if new_expense.is_credit and new_expense.supplier_id:
            supplier = tenant_query(Supplier).filter_by(id=new_expense.supplier_id).first()
            if supplier:
                _note_balance_reason(supplier, f"Credit purchase: {new_expense.description}" if new_expense.description else 'Credit purchase')
                supplier.balance += new_expense.amount

        # A payroll expense IS the payment: reduce what's owed to the employee,
        # same effect as (and now the same code path as) the Payroll page's own
        # "Pay Salary / Advance" action -- one source of truth either way.
        if employee:
            employee.balance -= amount

        db.session.commit()
        return jsonify(new_expense.to_dict()), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/expenses/<int:expense_id>', methods=['PUT'])
@jwt_required()
@admin_or_finance_required()
def update_expense(expense_id):
    try:
        data = request.json
        expense = tenant_query(Expense).filter_by(id=expense_id).first()
        if not expense:
            return jsonify({'message': 'Expense not found!'}), 404

        new_expense_date = datetime.strptime(data.get('date', expense.date.strftime('%Y-%m-%d')), '%Y-%m-%d')
        closed = _assert_day_open(_cal_day(expense.date), _cal_day(new_expense_date))
        if closed:
            return closed

        if 'category' in data:
            category = tenant_query(ExpenseCategory).filter_by(name=data['category']).first()
            if not category:
                return jsonify({'error': f"Category '{data['category']}' not found."}), 400
            expense.category_id = category.id

        new_amount = _parse_positive_amount(data.get('amount', expense.amount), 'Amount')
        new_is_credit = data.get('is_credit', expense.is_credit)
        raw_supplier_id = data.get('supplier_id', expense.supplier_id)
        new_supplier_id = int(raw_supplier_id) if raw_supplier_id not in (None, '') else None
        raw_employee_id = data.get('employee_id', expense.employee_id)
        new_employee_id = int(raw_employee_id) if raw_employee_id not in (None, '') else None
        if new_employee_id and not tenant_query(Employee).filter_by(id=new_employee_id).first():
            return jsonify({'error': 'Employee not found.'}), 400
        # Payroll and credit-purchase-from-supplier are mutually exclusive.
        if new_employee_id:
            new_is_credit = False
            new_supplier_id = None

        # No autoflush in between, so a same-supplier edit lands as one
        # balance-log row (net change) instead of a revert row + an apply row.
        with db.session.no_autoflush:
            # Revert whatever balance effect this expense previously had.
            if expense.is_credit and expense.supplier_id:
                old_supplier = tenant_query(Supplier).filter_by(id=expense.supplier_id).first()
                if old_supplier:
                    _note_balance_reason(old_supplier, f"Credit purchase edited: {expense.description}" if expense.description else 'Credit purchase edited')
                    old_supplier.balance -= expense.amount  # Revert old expense amount
            if expense.employee_id:
                old_employee = tenant_query(Employee).filter_by(id=expense.employee_id).first()
                if old_employee:
                    old_employee.balance += expense.amount  # Undo the earlier deduction

            expense.amount = new_amount
            expense.is_credit = new_is_credit
            expense.supplier_id = new_supplier_id if new_is_credit else None
            expense.employee_id = new_employee_id
            expense.description = data.get('description', expense.description)
            expense.paid_via = _paid_via(data, expense.paid_via)
            expense.date = datetime.strptime(data.get('date', expense.date.strftime('%Y-%m-%d')), '%Y-%m-%d')

            # Re-apply the balance effect for the (possibly changed) new state.
            if expense.is_credit and expense.supplier_id:
                new_supplier = tenant_query(Supplier).filter_by(id=expense.supplier_id).first()
                if new_supplier:
                    _note_balance_reason(new_supplier, f"Credit purchase edited: {expense.description}" if expense.description else 'Credit purchase edited')
                    new_supplier.balance += expense.amount  # Apply new expense amount
            if expense.employee_id:
                new_employee = tenant_query(Employee).filter_by(id=expense.employee_id).first()
                if new_employee:
                    new_employee.balance -= expense.amount

        db.session.commit()
        return jsonify(expense.to_dict()), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/expenses/<int:expense_id>', methods=['DELETE'])
@jwt_required()
@admin_or_finance_required()
def delete_expense(expense_id):
    try:
        expense = tenant_query(Expense).filter_by(id=expense_id).first()
        if not expense:
            return jsonify({'message': 'Expense not found!'}), 404

        closed = _assert_day_open(_cal_day(expense.date))
        if closed:
            return closed

        if expense.employee_id:
            employee = tenant_query(Employee).filter_by(id=expense.employee_id).first()
            if employee:
                employee.balance += expense.amount  # Undo the earlier deduction

        # A credit purchase added its amount to the supplier's balance owed; take it back off.
        if expense.is_credit and expense.supplier_id:
            supplier = tenant_query(Supplier).filter_by(id=expense.supplier_id).first()
            if supplier:
                _note_balance_reason(supplier, f"Credit purchase deleted: {expense.description}" if expense.description else 'Credit purchase deleted')
                supplier.balance -= expense.amount

        db.session.delete(expense)
        db.session.commit()
        return jsonify({'message': 'Expense deleted successfully!'}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500



# --- NEW: API Endpoints for the Receipts View ---

@app.route('/api/receipts', methods=['GET'])
@jwt_required()
def get_generated_receipts():
    search_query = request.args.get('search_query', '')
    query = tenant_query(GeneratedReceipt).join(Customer).order_by(GeneratedReceipt.billing_date.desc())

    if search_query:
        query = query.filter(Customer.name.ilike(f'%{search_query}%'))

    receipts = query.all()
    
    return jsonify([{
        'id': r.id,
        'receipt_number': r.receipt_number,
        'customer_id': r.customer_id,
        'customer_name': r.customer.name,
        'billing_date': r.billing_date.strftime('%Y-%m-%d'),
        'generation_date': r.generation_date.strftime('%Y-%m-%d %H:%M'),
        'print_count': r.print_count,
        'last_printed_date': r.last_printed_date.strftime('%Y-%m-%d %H:%M') if r.last_printed_date else 'Never',
        'receipt_data': json.loads(r.receipt_data)
    } for r in receipts])

def _take_receipt_numbers(count):
    """Reserve the next `count` slip numbers for the current business. The
    counter row stays locked until the caller commits, so a second request
    waits for it instead of reading the same last number."""
    if count <= 0:
        return []
    tid = current_tenant_id()
    counter = ReceiptCounter.query.filter_by(tenant_id=tid).with_for_update().first()
    if counter is None:
        start = db.session.query(func.max(GeneratedReceipt.receipt_number)).filter(
            GeneratedReceipt.tenant_id == tid).scalar() or 0
        try:
            with db.session.begin_nested():
                db.session.add(ReceiptCounter(tenant_id=tid, last_number=start))
        except IntegrityError:
            pass  # another request created it first
        counter = ReceiptCounter.query.filter_by(tenant_id=tid).with_for_update().first()
    first = counter.last_number + 1
    counter.last_number += count
    return list(range(first, first + count))


@app.route('/api/receipts/generate', methods=['POST'])
@jwt_required()
def generate_receipts_for_month():
    data = request.json
    year = data.get('year')
    month = data.get('month')

    if not year or not month:
        return jsonify({'error': 'Year and month are required.'}), 400

    # Find all unpaid payments for the specified month and year
    payments_to_process = tenant_query(Payment).filter(
        extract('year', Payment.date) == year,
        extract('month', Payment.date) == month,
        Payment.paid == False
    ).options(
        db.joinedload(Payment.customer).joinedload(Customer.subscription_plan)
    ).all()

    # Fetch all already-generated payment_ids for this batch in one query
    # instead of checking existence per payment.
    already_generated_ids = {
        pid for (pid,) in tenant_query(GeneratedReceipt).filter(
            GeneratedReceipt.payment_id.in_([p.id for p in payments_to_process])
        ).with_entities(GeneratedReceipt.payment_id).all()
    }

    new_payments = sorted((p for p in payments_to_process if p.id not in already_generated_ids),
                          key=lambda p: (p.date, p.id))
    numbers = _take_receipt_numbers(len(new_payments))

    generated_count = 0
    for payment, number in zip(new_payments, numbers):

        customer = payment.customer
        plan = customer.subscription_plan

        # Create a data snapshot for the receipt
        receipt_data_snapshot = {
            'customer_name': customer.name,
            'customer_address': customer.address,
            'customer_phone': customer.phone,
            'payment_date': payment.date.strftime('%Y-%m-%d'),
            'subscription_plan_details': plan.to_dict() if plan else {},
            'amount_on_record': payment.amount,
            'customer_new_balance': customer.balance # Balance at the time of generation
        }

        new_receipt_log = GeneratedReceipt(
            receipt_number=number,
            customer_id=customer.id,
            payment_id=payment.id,
            billing_date=payment.date,
            receipt_data=json.dumps(receipt_data_snapshot)
        )
        db.session.add(new_receipt_log)
        generated_count += 1
    
    db.session.commit()
    return jsonify({'message': f'{generated_count} new receipts generated for {month}/{year}.'}), 200

@app.route('/api/receipts/log_print', methods=['POST'])
@jwt_required()
def log_receipt_print():
    data = request.json
    receipt_ids = data.get('receipt_ids', [])
    
    if not receipt_ids:
        return jsonify({'error': 'No receipt IDs provided.'}), 400

    receipts_to_update = tenant_query(GeneratedReceipt).filter(GeneratedReceipt.id.in_(receipt_ids)).all()

    for receipt in receipts_to_update:
        receipt.print_count += 1
        receipt.last_printed_date = datetime.utcnow()

    db.session.commit()
    return jsonify({'message': f'Print logged for {len(receipts_to_update)} receipts.'}), 200


@app.route('/api/reports/active-subscriptions-by-plan', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_active_subscriptions_by_plan():
    """
    Get count of active subscriptions grouped by subscription plan
    """
    try:
        # Keep the order in which labels first appear in customer ID order.
        plan_groups = (
            tenant_query(Customer).filter_by(is_subscription_active=True)
            .with_entities(SubscriptionPlan.name, SubscriptionPlan.price, func.count(Customer.id))
            .outerjoin(SubscriptionPlan, Customer.subscription_plan_id == SubscriptionPlan.id)
            .group_by(SubscriptionPlan.name, SubscriptionPlan.price)
            .order_by(func.min(Customer.id))
            .all()
        )

        # Distinct groups can still produce the same formatted label.
        plan_counts = {}
        for name, price, count in plan_groups:
            plan_key = f"{name} - ${price}" if name is not None else 'No Plan - $0'
            plan_counts[plan_key] = plan_counts.get(plan_key, 0) + count
        
        # Convert to the expected format
        result = []
        for plan_name_with_price, count in plan_counts.items():
            result.append({
                'plan_name': plan_name_with_price,
                'active_count': count
            })
            
        return jsonify(result), 200

    except Exception as e:
        print(f"Error occurred: {str(e)}")
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/reports/collector-progress', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_collector_progress():
    try:
        start_date_str = request.args.get('start_date')
        end_date_str = request.args.get('end_date')

        if not start_date_str or not end_date_str:
            return jsonify({'error': 'start_date and end_date are required'}), 400

        # Whole business-local days. What a collector brought in is the amount
        # actually collected (a partial collection is less than the bill), and
        # a refund row is never a collection.
        since, until = _instant_bounds(*_report_days(start_date_str, end_date_str))
        collected = func.coalesce(Payment.collected_amount, Payment.amount)
        collector_query = db.session.query(
            User.username,
            func.sum(collected * Payment.fx_rate_to_reporting).label('total_amount'),
            func.count(Payment.id).label('total_payments')
        ).join(Payment, Payment.collected_by_id == User.id)         .filter(
             Payment.tenant_id == current_tenant_id(),
             Payment.is_refund.isnot(True),
             Payment.collected_at >= since,
             Payment.collected_at < until
         ).group_by(User.username).all()

        results = []
        for row in collector_query:
            results.append({
                'collector_name': row.username,
                'total_amount': float(row.total_amount or 0),
                'total_payments': row.total_payments
            })

        return jsonify(results), 200

    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

_ADJUSTMENT_CATEGORY = 'Over/short adjustment'
_CASH_IN_CATEGORIES = ('Customer payments', 'Reseller collections', 'Manual cash-in',
                       'Transfer from Cash', 'Transfer from Whish', _ADJUSTMENT_CATEGORY)
_CASH_OUT_CATEGORIES = ('Expenses', 'Payroll', 'Supplier payments', 'Upstream top-ups', 'Customer refunds',
                        'Transfer to Whish', 'Transfer to Cash', _ADJUSTMENT_CATEGORY)
# Moves between the two accounts: shown per channel and in running balances,
# left out of the combined in/out/net (they net to zero overall).
_TRANSFER_CATEGORIES = ('Transfer from Cash', 'Transfer from Whish', 'Transfer to Whish', 'Transfer to Cash')
_WHISH_VIA = ('whish', 'whish_transfer')


# --- Business timezone + closed-day lock ------------------------------------
# See docs/superpowers/specs/2026-10-06-day-close-design.md.

def _zone_for(settings):
    """The tenant's ZoneInfo (Asia/Beirut when unset or no longer valid)."""
    name = (getattr(settings, 'timezone', None) or DEFAULT_TIMEZONE)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return ZoneInfo(DEFAULT_TIMEZONE)


def _request_cache():
    """Per-request scratch dict (None outside a request, so nothing goes stale)."""
    return request.environ if has_request_context() else None


def _tenant_zone():
    cache = _request_cache()
    key = '_tenant_zone_cache'
    if cache is not None and key in cache:
        return cache[key]
    zone = _zone_for(tenant_query(BusinessSettings).first())
    if cache is not None:
        cache[key] = zone
    return zone


def _is_calendar_value(dt):
    return dt.hour == 0 and dt.minute == 0 and dt.second == 0 and dt.microsecond == 0


def _local_day(settings, dt, calendar=False):
    """The business-local date of a stored naive-UTC timestamp. For a
    calendar-type column (a date typed into a form, stored as midnight) a
    midnight value IS the date it names; everything else is a UTC instant
    converted into the tenant's zone (DST handled per row)."""
    if calendar and _is_calendar_value(dt):
        return dt.date()
    return dt.replace(tzinfo=timezone.utc).astimezone(_zone_for(settings)).date()


def _local_stamp(settings, dt, calendar=False):
    if calendar and _is_calendar_value(dt):
        return dt.strftime('%Y-%m-%d')
    return dt.replace(tzinfo=timezone.utc).astimezone(_zone_for(settings)).strftime('%Y-%m-%d %H:%M')


def _tenant_today():
    """Today's date in the tenant's zone."""
    return datetime.now(_tenant_zone()).date()


def _tenant_today_dt():
    """Tenant-zone today as a calendar value (midnight), for date defaults."""
    return datetime.combine(_tenant_today(), datetime.min.time())


def _cal_day(dt):
    """Tenant-local day of a calendar-type timestamp (Expense.date, ...)."""
    if dt is None:
        return None
    if _is_calendar_value(dt):
        return dt.date()
    return dt.replace(tzinfo=timezone.utc).astimezone(_tenant_zone()).date()


def _inst_day(dt):
    """Tenant-local day of an instant-type timestamp (collected_at, ...)."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(_tenant_zone()).date()


def _local_day_start_utc(zone, day):
    """Naive-UTC instant at which local `day` begins in `zone`."""
    return datetime.combine(day, datetime.min.time(), tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)


def _latest_close_day():
    latest = db.session.query(func.max(DayClose.day)).filter(
        DayClose.tenant_id == current_tenant_id()).scalar()
    if isinstance(latest, str):
        latest = datetime.strptime(latest[:10], '%Y-%m-%d').date()
    return latest


def _locked_through():
    """Latest closed day for the current tenant (None if nothing is closed).
    One query per request."""
    cache = _request_cache()
    key = '_locked_through_cache'
    if cache is not None and key in cache:
        return cache[key]
    latest = _latest_close_day()
    if cache is not None:
        cache[key] = latest
    return latest


def _assert_day_open(*days):
    """None when every given day is open; otherwise the (response, 409) a route
    returns as-is: `err = _assert_day_open(d); if err: return err`. Returned
    rather than raised because most guarded routes wrap their body in a broad
    `except Exception` that would swallow an exception."""
    locked = _locked_through()
    if locked is None:
        return None
    for day in days:
        if day is not None and day <= locked:
            msg = f"Day {day.isoformat()} is closed — ask an admin to reopen it."
            return jsonify({'error': msg, 'message': msg, 'code': 'day_closed'}), 409
    return None


def _payment_flow_day(p):
    """The cash-flow day of a customer payment row, or None when the row isn't
    money moving (unpaid, gratis, reverted, settled from credit)."""
    if not p.paid or p.is_gratis or p.settled_from_credit:
        return None
    when = p.collected_at or p.paid_at
    # reverted_at is never cleared, so a bill reverted and then paid again
    # still carries it; only a revert stamped after the current collection is
    # in effect (same rule as _payment_not_reverted, which the cash flow uses).
    if p.reverted_at is not None and (when is None or p.reverted_at >= when):
        return None
    return _inst_day(when)


def _locked_payment_day(payments):
    """First locked cash-flow day among `payments`, or None."""
    locked = _locked_through()
    if locked is None:
        return None
    for p in payments:
        day = _payment_flow_day(p)
        if day is not None and day <= locked:
            return day
    return None


def _cash_flow_entries(win_start, win_end, settings, *, balance_only=False):
    """Every money movement whose raw timestamp falls in [win_start, win_end)
    (naive UTC, deliberately a day wider than needed on each side), as
    (channel, direction, category, local_date, amount, time_str, description,
    created) with channel 'cash' or 'whish'. `created` is when the record was
    created/confirmed (None when unknown), used to flag "changed after close".

    Two kinds of timestamp live in these tables: real instants (utcnow,
    collected_at, ...) and calendar dates typed into a form (an expense's
    "Date" field -> midnight, no zone). A midnight value of a calendar column
    is taken as the calendar date it names; anything else is a UTC instant
    converted into the business timezone (settings.timezone).

    Customer payments: Whish (payment link or a transfer to the business's
    Whish account) goes to the whish channel; cash follows
    get_daily_cash_report's collector rules. Refunds go out of whichever account
    they were paid from (collected_via, set by refund_payment). A bill settled from existing
    credit, gratis and reverted payments are not money moving at all.
    Everything else follows its own paid_via (NULL = cash). Each DayClose adds
    an over/short adjustment per account on its day.

    balance_only selects scalar columns and leaves display fields empty,
    retaining the same movement rules for the running balance pass."""
    # Historical balances use the same classification and date rules, but only
    # scalar columns: no entities, relationships, descriptions or time strings.
    def rows(model, *filters):
        query = tenant_query(model).filter(*filters)
        if balance_only:
            columns = {
                Payment: ('collected_at', 'paid_at', 'amount', 'fx_rate_to_reporting',
                          'is_refund', 'collected_via', 'collected_by_id', 'received_by_id', 'pre_payment'),
                ResellerPayment: ('date', 'paid_via', 'amount'),
                Expense: ('date', 'paid_via', 'amount', 'employee_id'),
                SupplierPayment: ('payment_date', 'paid_via', 'amount'),
                SalaryPayment: ('payment_date', 'amount'),
                CashEntry: ('date', 'account', 'amount', 'created_at'),
                AccountTransfer: ('date', 'from_account', 'to_account', 'amount', 'created_at'),
                UpstreamProviderPayment: ('date', 'paid_via', 'amount'),
                DayClose: ('day', 'expected_cash', 'counted_cash', 'expected_whish', 'counted_whish'),
            }[model]
            return query.with_entities(*(getattr(model, col) for col in columns)).all()
        if model is Payment:
            query = query.options(db.joinedload(Payment.customer))
        return query.all()

    def local_day(dt, calendar=False):
        return _local_day(settings, dt, calendar)

    def stamp(dt, calendar=False):
        return '' if balance_only else _local_stamp(settings, dt, calendar)

    def channel(paid_via):
        return 'whish' if paid_via == 'whish' else 'cash'

    out = []
    when = func.coalesce(Payment.collected_at, Payment.paid_at)
    payments = rows(Payment,
        Payment.paid == True,
        Payment.is_gratis == False,
        _payment_not_reverted(),
        Payment.settled_from_credit.isnot(True),
        when >= win_start, when < win_end,
    )
    for p in payments:
        t = p.collected_at or p.paid_at
        amount = p.amount * float(p.fx_rate_to_reporting)
        name = '' if balance_only else p.customer.name if p.customer else 'Unknown customer'
        made = p.paid_at
        if p.is_refund:
            ch = 'whish' if p.collected_via in _WHISH_VIA else 'cash'
            out.append((ch, 'out', 'Customer refunds', local_day(t), amount, stamp(t), '' if balance_only else f"Refund to {name}", made))
        elif p.collected_via in _WHISH_VIA:
            how = 'payment link' if p.collected_via == 'whish' else 'transfer'
            out.append(('whish', 'in', 'Customer payments', local_day(t), amount, stamp(t),
                        '' if balance_only else f"{name} (Whish {how})", made))
        elif p.collected_via is None and (p.collected_by_id or p.received_by_id or p.pre_payment):
            out.append(('cash', 'in', 'Customer payments', local_day(t), amount, stamp(t), name, made))

    for rp in rows(ResellerPayment,
            ResellerPayment.type == 'payment_received',
            ResellerPayment.date >= win_start, ResellerPayment.date < win_end):
        name = '' if balance_only else rp.reseller.name if rp.reseller else 'Unknown reseller'
        out.append((channel(rp.paid_via), 'in', 'Reseller collections', local_day(rp.date), float(rp.amount),
                    stamp(rp.date), name, rp.date))

    for e in rows(Expense,
            Expense.is_credit == False, Expense.date >= win_start, Expense.date < win_end):
        cat = 'Payroll' if e.employee_id else 'Expenses'
        label = '' if balance_only else e.category.name if e.category else 'Expense'
        desc = f"{label}: {e.description}" if not balance_only and e.description else label
        out.append((channel(e.paid_via), 'out', cat, local_day(e.date, True), float(e.amount),
                    stamp(e.date, True), desc, None))

    for sp in rows(SupplierPayment,
            SupplierPayment.payment_date >= win_start, SupplierPayment.payment_date < win_end):
        name = '' if balance_only else sp.supplier.name if sp.supplier else 'Unknown supplier'
        desc = f"{name}: {sp.reference_note}" if not balance_only and sp.reference_note else name
        out.append((channel(sp.paid_via), 'out', 'Supplier payments', local_day(sp.payment_date, True),
                    float(sp.amount), stamp(sp.payment_date, True), desc, None))

    # Legacy payroll rows from before payroll moved onto Expense (see get_expenses).
    for sal in rows(SalaryPayment,
            SalaryPayment.payment_date >= win_start, SalaryPayment.payment_date < win_end):
        name = '' if balance_only else sal.employee.name if sal.employee else 'Unknown employee'
        out.append(('cash', 'out', 'Payroll', local_day(sal.payment_date, True), float(sal.amount),
                    stamp(sal.payment_date, True), name, None))

    for ce in rows(CashEntry, CashEntry.date >= win_start, CashEntry.date < win_end):
        out.append((channel(ce.account), 'in', 'Manual cash-in', local_day(ce.date, True), float(ce.amount),
                    stamp(ce.date, True), '' if balance_only else ce.reason, ce.created_at))

    for tr in rows(AccountTransfer,
            AccountTransfer.date >= win_start, AccountTransfer.date < win_end):
        src, dst = channel(tr.from_account), channel(tr.to_account)
        ld, ts, amt = local_day(tr.date, True), stamp(tr.date, True), float(tr.amount)
        out.append((src, 'out', '' if balance_only else f"Transfer to {dst.capitalize()}", ld, amt, ts, '' if balance_only else (tr.note or ''), tr.created_at))
        out.append((dst, 'in', '' if balance_only else f"Transfer from {src.capitalize()}", ld, amt, ts, '' if balance_only else (tr.note or ''), tr.created_at))

    for up in rows(UpstreamProviderPayment,
            UpstreamProviderPayment.type == 'balance_topup',
            UpstreamProviderPayment.date >= win_start, UpstreamProviderPayment.date < win_end):
        name = '' if balance_only else up.upstream_provider.name if up.upstream_provider else 'Upstream'
        out.append((channel(up.paid_via), 'out', 'Upstream top-ups', local_day(up.date), float(up.amount),
                    stamp(up.date), name, up.date))

    # Day-close over/short adjustments (real money, so they count in totals).
    for dc in rows(DayClose,
            DayClose.day >= win_start.date(), DayClose.day <= win_end.date()):
        desc = '' if balance_only else (dc.note or 'Cash count')
        ts = '' if balance_only else (stamp(dc.closed_at) if dc.closed_at else dc.day.isoformat())
        for ch, diff in (('cash', round(float(dc.counted_cash) - float(dc.expected_cash), 4)),
                         ('whish', round(float(dc.counted_whish) - float(dc.expected_whish), 4))):
            if abs(diff) >= 0.00005:
                out.append((ch, 'in' if diff > 0 else 'out', _ADJUSTMENT_CATEGORY, dc.day, abs(diff), ts, desc, None))
    return out


def _cash_flow_for_day(day, settings):
    """In / out / net for local calendar day `day`, per channel (cash, Whish)
    and in total, plus the running balance of each once an opening balance is
    set and `day` is on or after its date.

    Keys: cash_in/cash_out/net (cash only, unchanged from before Whish was
    added), whish_in/whish_out/whish_net, total_in/total_out/total_net, and
    cash_/whish_/total_ start and end (None when not tracked). Also `close`
    (the day's DayClose or None), `locked_through` and `closable`."""
    opening_date = settings.cash_opening_date if settings else None
    opening_cash = settings.cash_opening_amount if settings else None
    has_opening = opening_date is not None and opening_cash is not None
    opening_whish = float((settings.whish_opening_amount if settings else None) or 0)
    first = min(opening_date, day) if has_opening else day
    # One day of slack on each side covers the local/UTC shift either way.
    win_start = datetime.combine(day - timedelta(days=1), datetime.min.time())
    win_end = datetime.combine(day + timedelta(days=2), datetime.min.time())

    sections = {(ch, d): {c: [] for c in (_CASH_IN_CATEGORIES if d == 'in' else _CASH_OUT_CATEGORIES)}
                for ch in ('cash', 'whish') for d in ('in', 'out')}
    before = {'cash': 0.0, 'whish': 0.0}  # net since the opening date, up to (not including) `day`
    if has_opening and opening_date < day:
        history_start = datetime.combine(first - timedelta(days=1), datetime.min.time())
        # The overlapping slack handles instants on either side of local
        # midnight. Only this pass accumulates before, avoiding double counts.
        history_end = datetime.combine(day + timedelta(days=1), datetime.min.time())
        for ch, direction, _, ld, amount, _, _, _ in _cash_flow_entries(
                history_start, history_end, settings, balance_only=True):
            if opening_date <= ld < day:
                before[ch] += amount if direction == 'in' else -amount
    adj_today = {'cash': 0.0, 'whish': 0.0}  # this day's own over/short adjustment, signed
    day_entries = []
    for ch, direction, cat, ld, amount, t, desc, created in _cash_flow_entries(win_start, win_end, settings):
        if ld == day:
            sections[(ch, direction)][cat].append({'time': t, 'description': desc, 'amount': round(amount, 4)})
            day_entries.append((ch, direction, amount, cat, created))
            if cat == _ADJUSTMENT_CATEGORY:
                adj_today[ch] += amount if direction == 'in' else -amount

    def summarize(ch, direction):
        items = []
        for cat, entries in sections[(ch, direction)].items():
            if entries:
                entries.sort(key=lambda x: x['time'])
                items.append({'category': cat, 'count': len(entries),
                              'total': round(sum(x['amount'] for x in entries), 4), 'entries': entries})
        return {'total': round(sum(i['total'] for i in items), 4), 'items': items}

    def transfer_total(direction):
        return sum(i['total'] for ch in ('cash', 'whish') for i in summarize(ch, direction)['items']
                   if i['category'] in _TRANSFER_CATEGORIES)

    cash_in, cash_out = summarize('cash', 'in'), summarize('cash', 'out')
    whish_in, whish_out = summarize('whish', 'in'), summarize('whish', 'out')
    net = round(cash_in['total'] - cash_out['total'], 4)
    whish_net = round(whish_in['total'] - whish_out['total'], 4)
    total_in = round(cash_in['total'] + whish_in['total'] - transfer_total('in'), 4)
    total_out = round(cash_out['total'] + whish_out['total'] - transfer_total('out'), 4)
    result = {
        'day': day.isoformat(),
        'cash_in': cash_in, 'cash_out': cash_out, 'net': net,
        'whish_in': whish_in, 'whish_out': whish_out, 'whish_net': whish_net,
        'total_in': total_in, 'total_out': total_out,
        'total_net': round(total_in - total_out, 4),
        'opening': ({'date': opening_date.isoformat(), 'amount': float(opening_cash),
                     'whish_amount': opening_whish} if has_opening else None),
        'cash_start': None, 'cash_end': None,
        'whish_start': None, 'whish_end': None,
        'total_start': None, 'total_end': None,
    }
    if has_opening and day >= opening_date:
        cash_start = round(float(opening_cash) + before['cash'], 4)
        whish_start = round(opening_whish + before['whish'], 4)
        result.update({
            'cash_start': cash_start, 'cash_end': round(cash_start + net, 4),
            'whish_start': whish_start, 'whish_end': round(whish_start + whish_net, 4),
            'total_start': round(cash_start + whish_start, 4),
            'total_end': round(cash_start + whish_start + net + whish_net, 4),
        })

    dc = tenant_query(DayClose).filter_by(day=day).first()
    close = None
    if dc is not None:
        # "Changed after close": only movements ON this day whose record was
        # created/confirmed after closed_at, signed (in +, out -) per channel.
        # Nothing cascades from earlier days, so a late movement flags only its own day.
        late = {'cash': 0.0, 'whish': 0.0}
        late_count = 0
        for ch, direction, amount, cat, created in day_entries:
            if cat != _ADJUSTMENT_CATEGORY and created is not None and dc.closed_at and created > dc.closed_at:
                late[ch] += amount if direction == 'in' else -amount
                late_count += 1
        late_cash, late_whish = round(late['cash'], 4), round(late['whish'], 4)
        close = dc.to_dict(_zone_for(settings))
        close['late'] = {'cash': late_cash, 'whish': late_whish, 'count': late_count}
    latest = _latest_close_day()
    today = datetime.now(_zone_for(settings)).date()
    result['close'] = close
    result['locked_through'] = latest.isoformat() if latest else None
    result['closable'] = bool(has_opening and day >= opening_date and day <= today
                              and (latest is None or day > latest))
    return result


def _parse_money_form(data):
    """(amount, date, error) shared by the cash-entry / transfer endpoints."""
    try:
        amount = float(data.get('amount'))
    except (TypeError, ValueError):
        return None, None, 'Amount must be a number.'
    if not (0 < amount < float('inf')):
        return None, None, 'Amount must be greater than zero.'
    raw_date = data.get('date')
    try:
        date = (datetime.strptime(raw_date, '%Y-%m-%d') if raw_date
                else _tenant_today_dt())
    except (TypeError, ValueError):
        return None, None, 'Use date YYYY-MM-DD.'
    return amount, date, None


def _dated_list(model):
    query = tenant_query(model)
    try:
        if request.args.get('start_date'):
            query = query.filter(model.date >= datetime.strptime(request.args['start_date'][:10], '%Y-%m-%d'))
        if request.args.get('end_date'):  # inclusive of the whole end day
            query = query.filter(model.date < datetime.strptime(request.args['end_date'][:10], '%Y-%m-%d')
                                 + timedelta(days=1))
    except ValueError:
        return jsonify({'error': 'Use dates as YYYY-MM-DD.'}), 400
    return jsonify([r.to_dict() for r in query.order_by(model.date.desc(), model.id.desc()).all()])


@app.route('/api/cash-entries', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_cash_entries():
    return _dated_list(CashEntry)


@app.route('/api/cash-entries', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@no_double_submit
def add_cash_entry():
    data = request.get_json(silent=True) or {}
    account = data.get('account')
    if account not in _MONEY_ACCOUNTS:
        return jsonify({'error': "Account must be 'cash' or 'whish'."}), 400
    reason = data.get('reason')
    reason = reason.strip() if isinstance(reason, str) else ''
    if not reason:
        return jsonify({'error': 'A reason is required.'}), 400
    amount, date, err = _parse_money_form(data)
    if err:
        return jsonify({'error': err}), 400
    closed = _assert_day_open(_cal_day(date))
    if closed:
        return closed
    user = _current_user()
    entry = new_for_tenant(CashEntry, account=account, amount=amount, reason=reason[:200], date=date,
                      created_by_id=user.id if user else None)
    db.session.add(entry)
    db.session.commit()
    return jsonify(entry.to_dict()), 201


@app.route('/api/cash-entries/<int:entry_id>', methods=['DELETE'])
@jwt_required()
@admin_required()
def delete_cash_entry(entry_id):
    entry = tenant_query(CashEntry).filter_by(id=entry_id).first()
    if not entry:
        return jsonify({'message': 'Cash entry not found!'}), 404
    closed = _assert_day_open(_cal_day(entry.date))
    if closed:
        return closed
    db.session.delete(entry)
    db.session.commit()
    return jsonify({'message': 'Cash entry deleted.'}), 200


@app.route('/api/account-transfers', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_account_transfers():
    return _dated_list(AccountTransfer)


@app.route('/api/account-transfers', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@no_double_submit
def add_account_transfer():
    data = request.get_json(silent=True) or {}
    from_account, to_account = data.get('from_account'), data.get('to_account')
    if from_account not in _MONEY_ACCOUNTS or to_account not in _MONEY_ACCOUNTS:
        return jsonify({'error': "Accounts must be 'cash' or 'whish'."}), 400
    if from_account == to_account:
        return jsonify({'error': 'From and to accounts must differ.'}), 400
    amount, date, err = _parse_money_form(data)
    if err:
        return jsonify({'error': err}), 400
    closed = _assert_day_open(_cal_day(date))
    if closed:
        return closed
    note = data.get('note')
    note = note.strip()[:200] if isinstance(note, str) and note.strip() else None
    user = _current_user()
    transfer = new_for_tenant(AccountTransfer, from_account=from_account, to_account=to_account, amount=amount,
                               note=note, date=date, created_by_id=user.id if user else None)
    db.session.add(transfer)
    db.session.commit()
    return jsonify(transfer.to_dict()), 201


@app.route('/api/account-transfers/<int:transfer_id>', methods=['DELETE'])
@jwt_required()
@admin_required()
def delete_account_transfer(transfer_id):
    transfer = tenant_query(AccountTransfer).filter_by(id=transfer_id).first()
    if not transfer:
        return jsonify({'message': 'Transfer not found!'}), 404
    closed = _assert_day_open(_cal_day(transfer.date))
    if closed:
        return closed
    db.session.delete(transfer)
    db.session.commit()
    return jsonify({'message': 'Transfer deleted.'}), 200


@app.route('/api/reports/cash-opening', methods=['PUT'])
@jwt_required()
@admin_or_finance_required()
def set_cash_opening():
    """Set (or clear, with date null) the opening balances -- cash in the box
    and money in the Whish account at the start of `date` -- the Daily Cash
    report's running balances start from."""
    data = request.json or {}
    if _latest_close_day() is not None:
        msg = 'The opening balance cannot be changed once a day has been closed.'
        return jsonify({'error': msg, 'message': msg, 'code': 'opening_locked'}), 409
    settings = tenant_query(BusinessSettings).first()
    if not settings:
        # Same defaults update_business_settings uses for a tenant that never saved Settings.
        settings = BusinessSettings(business_name="Default Business", address="", mobile="")
        db.session.add(settings)
    if not data.get('date'):
        settings.cash_opening_date = None
        settings.cash_opening_amount = None
        settings.whish_opening_amount = None
    else:
        try:
            settings.cash_opening_date = datetime.strptime(data['date'], '%Y-%m-%d').date()
            settings.cash_opening_amount = float(data.get('amount'))
            whish = data.get('whish_amount')
            settings.whish_opening_amount = float(whish) if whish not in (None, '') else 0.0
        except (TypeError, ValueError):
            return jsonify({'error': 'Use date YYYY-MM-DD and numeric amounts.'}), 400
    db.session.commit()
    return jsonify({'message': 'Opening balances saved.'}), 200


def _finite_amount(raw):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


@app.route('/api/day-closes', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def list_day_closes():
    try:
        limit = max(1, min(int(request.args.get('limit', 50)), 500))
    except ValueError:
        return jsonify({'error': 'limit must be a number.'}), 400
    zone = _tenant_zone()
    rows = tenant_query(DayClose).order_by(DayClose.day.desc()).limit(limit).all()
    return jsonify([r.to_dict(zone) for r in rows]), 200


@app.route('/api/day-closes', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
def create_day_close():
    """Close a day with the cash and Whish balances actually counted. The
    difference to the register's expected end balance is stored and becomes an
    over/short adjustment on that day."""
    data = request.get_json(silent=True) or {}
    try:
        day = datetime.strptime(str(data.get('day'))[:10], '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'error': 'Use day as YYYY-MM-DD.'}), 400
    counted_cash = _finite_amount(data.get('counted_cash'))
    counted_whish = _finite_amount(data.get('counted_whish'))
    if counted_cash is None or counted_whish is None:
        return jsonify({'error': 'counted_cash and counted_whish must be numbers.'}), 400
    note = data.get('note')
    note = note.strip()[:200] if isinstance(note, str) and note.strip() else None

    settings = tenant_query(BusinessSettings).first()
    if (not settings or settings.cash_opening_date is None or settings.cash_opening_amount is None):
        return jsonify({'error': 'Set the opening balance before closing a day.'}), 400
    if day < settings.cash_opening_date:
        return jsonify({'error': 'A day before the opening balance date cannot be closed.'}), 400
    if day > _tenant_today():
        return jsonify({'error': 'A future day cannot be closed.'}), 400
    latest = _latest_close_day()
    if latest is not None and day <= latest:
        msg = (f'Day {day.isoformat()} is already closed.' if day == latest
               else f'Days up to {latest.isoformat()} are already closed; close a later day.')
        return jsonify({'error': msg, 'message': msg, 'code': 'day_closed'}), 409

    flow = _cash_flow_for_day(day, settings)
    user = _current_user()
    close = new_for_tenant(
        DayClose, day=day,
        expected_cash=flow['cash_end'], counted_cash=round(counted_cash, 4),
        expected_whish=flow['whish_end'], counted_whish=round(counted_whish, 4),
        note=note, closed_by_id=user.id if user else None, closed_at=datetime.utcnow())
    db.session.add(close)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({'error': f'Day {day.isoformat()} is already closed.', 'code': 'day_closed'}), 409
    return jsonify(close.to_dict(_zone_for(settings))), 201


@app.route('/api/day-closes/<int:close_id>', methods=['DELETE'])
@jwt_required()
@admin_required()
def reopen_day_close(close_id):
    """Reopen the latest closed day (admin only); its adjustment disappears."""
    close = tenant_query(DayClose).filter_by(id=close_id).first()
    if not close:
        return jsonify({'message': 'Day close not found!', 'error': 'Day close not found!'}), 404
    latest = _latest_close_day()
    if latest is not None and close.day != latest:
        msg = f'Only the latest closed day ({latest.isoformat()}) can be reopened.'
        return jsonify({'error': msg, 'message': msg, 'code': 'not_latest_close'}), 409
    day = close.day
    db.session.delete(close)
    db.session.commit()
    return jsonify({'message': f'Day {day.isoformat()} reopened.'}), 200


@app.route('/api/reports/daily-cash', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_daily_cash_report():
    """Cash reconciliation for one calendar day: how much cash each field
    collector collected, plus an 'Office / Direct' bucket for payments with
    no field collector but a confirming staff member (received_by_id) or a
    genuine standalone prepayment (pre_payment=True). A payment with none of
    collected_by_id/received_by_id/pre_payment -- e.g. a bill auto-settled
    from a customer's existing credit balance -- is excluded entirely, since
    no cash actually changed hands. See
    docs/superpowers/specs/2026-09-22-daily-cash-report-design.md.
    """
    try:
        current_username = get_jwt_identity()
        current_user = User.query.filter_by(username=current_username).first()
        roles = [r.strip().lower() for r in current_user.role.split(',')]
        if 'admin' not in roles and 'finance' not in roles:
            return jsonify({'message': 'Unauthorized. Only finance or admin can view the daily cash report.'}), 403

        settings = tenant_query(BusinessSettings).first()
        day_param = request.args.get('day')
        start_date_str = request.args.get('start_date')
        end_date_str = request.args.get('end_date')
        if day_param:
            # Preferred: the business-local day, converted with the tenant's zone.
            try:
                day = datetime.strptime(day_param[:10], '%Y-%m-%d').date()
            except ValueError:
                return jsonify({'error': 'Use day as YYYY-MM-DD.'}), 400
            zone = _zone_for(settings)
            start_date = _local_day_start_utc(zone, day)
            end_date = _local_day_start_utc(zone, day + timedelta(days=1))
            start_date_str = start_date.strftime('%Y-%m-%dT%H:%M:%S.000Z')
            end_date_str = end_date.strftime('%Y-%m-%dT%H:%M:%S.000Z')
        else:
            if not start_date_str or not end_date_str:
                return jsonify({'error': 'start_date and end_date are required'}), 400
            # Legacy: the caller (the frontend's localDayRange()) already computed the
            # exact local-day boundary -- unlike get_collector_progress, this
            # endpoint must NOT reinterpret/override the time component.
            start_date = datetime.fromisoformat(start_date_str.replace('Z', '+00:00')).replace(tzinfo=None)
            end_date = datetime.fromisoformat(end_date_str.replace('Z', '+00:00')).replace(tzinfo=None)
            # The local calendar day this report is for. The caller sends local
            # midnight as a UTC instant, so +12h lands mid-day for any zone
            # within +/-12h of UTC.
            day = (start_date + timedelta(hours=12)).date()

        payments = tenant_query(Payment).filter(
            Payment.paid == True,
            Payment.collected_via.is_(None),   # cash: everything that isn't Whish
            Payment.is_gratis == False,
            Payment.is_refund == False,
            _payment_not_reverted(),
            func.coalesce(Payment.collected_at, Payment.paid_at) >= start_date,
            func.coalesce(Payment.collected_at, Payment.paid_at) < end_date,
        ).options(
            db.joinedload(Payment.customer),
            db.joinedload(Payment.collected_by),
        ).all()

        groups = {}
        grand_total = 0.0
        for p in payments:
            # fx_rate_to_reporting is NOT NULL (default 1) -- see Global
            # Constraints, no missing-rate case to handle.
            reporting_amount = p.amount * float(p.fx_rate_to_reporting)

            if p.collected_by_id:
                key = p.collected_by_id
                name = p.collected_by.username if p.collected_by else 'Unknown'
                is_office = False
            elif p.received_by_id or p.pre_payment:
                key = 'office'
                name = 'Office / Direct'
                is_office = True
            else:
                # No field collector, no confirming staff member, and not a
                # standalone prepayment -- e.g. a recurring bill silently
                # auto-settled from the customer's existing credit balance
                # (apply_customer_balance_to_unpaid_payments). No cash
                # actually changed hands on this day; exclude it entirely
                # rather than counting it as office cash.
                continue

            group = groups.setdefault(key, {
                'collector_id': p.collected_by_id,
                'collector_name': name,
                'is_office': is_office,
                'total': 0.0,
                'payment_count': 0,
                'payments': [],
            })
            when = p.collected_at or p.paid_at
            group['total'] += reporting_amount
            group['payment_count'] += 1
            group['payments'].append({
                'id': p.id,
                'customer_name': p.customer.name if p.customer else None,
                'amount': p.amount,
                'currency': p.currency,
                'reporting_amount': reporting_amount,
                'time': when.strftime('%Y-%m-%d %H:%M:%S') if when else None,
            })
            grand_total += reporting_amount

        # Highest-collecting field collector first; Office / Direct always last,
        # regardless of its own total -- it's a different kind of bucket, not
        # another collector to rank (spec: Frontend section).
        group_list = sorted(groups.values(), key=lambda g: (g['is_office'], -g['total']))

        reporting_currency = settings.reporting_currency if settings else 'USD'

        return jsonify({
            'date_start': start_date_str,
            'date_end': end_date_str,
            'grand_total': grand_total,
            'reporting_currency': reporting_currency,
            'groups': group_list,
            'cash_flow': _cash_flow_for_day(day, settings),
        }), 200

    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

def _logged_manual_adjustments(column):
    """{party_id: net change} of the BalanceLog rows that are direct edits or
    opening balances (no ledger row behind them) for one party column."""
    rows = db.session.query(
        column, func.sum(BalanceLog.balance_after - BalanceLog.balance_before)
    ).filter(
        BalanceLog.tenant_id == current_tenant_id(), column.isnot(None),
        or_(BalanceLog.reason.in_(('Balance edited manually', 'Opening balance', 'Fixed credit balance set')),
            BalanceLog.reason.like('Adjustment: %')),
    ).group_by(column).all()
    return {pid: float(total or 0) for pid, total in rows}


def _balance_mismatches(parties, expected, manual):
    """Rows for every party whose stored balance differs from what its history
    explains. `unexplained` leaves out the manual edits the balance log knows
    about (edits made before the log existed still show up here)."""
    out = []
    for p in parties:
        stored = float(p.balance or 0)
        from_history = round(expected.get(p.id, 0.0), 4)
        difference = round(stored - from_history, 4)
        if abs(difference) <= _MONEY_EPS:
            continue
        logged = round(manual.get(p.id, 0.0), 4)
        out.append({
            'id': p.id, 'name': p.name,
            'stored_balance': stored,
            'balance_from_history': from_history,
            'difference': difference,
            'manual_edits_logged': logged,
            'unexplained': round(difference - logged, 4),
        })
    out.sort(key=lambda r: -abs(r['unexplained']))
    return out


@app.route('/api/reports/reconciliation', methods=['GET'])
@admin_required()
def get_reconciliation_report():
    """READ-ONLY health check (finance roadmap step 0): recompute every
    customer, reseller, supplier and employee balance from its own history and
    list the ones that disagree with the stored balance, plus payments refunded
    for more than was received and bills marked paid with no money behind them.
    Changes nothing -- it measures, and guards against regressions."""
    tid = current_tenant_id()

    # Customers: what each kind of row does to the balance (see
    # _balance_delta_on_delete for the same rules read the other way round).
    amount = Payment.amount
    effect = db.case(
        (Payment.is_refund.is_(True), db.case((Payment.paid.is_(True), -amount), else_=0)),
        (Payment.pre_payment.is_(True), db.case((Payment.paid.is_(True), amount), else_=0)),
        (db.or_(Payment.paid.isnot(True), Payment.settled_from_credit.is_(True)), -amount),
        else_=0,
    )
    customer_expected = {cid: float(total or 0) for cid, total in db.session.query(
        Payment.customer_id, func.sum(effect)).filter(Payment.tenant_id == tid).group_by(Payment.customer_id).all()}
    # A reseller's customers are billed to the reseller: no bills, no balance.
    customers = tenant_query(Customer).all()

    # Resellers: charges add to what they owe; collections and discounts reduce it.
    reseller_effect = db.case((ResellerPayment.type == 'credit_added', ResellerPayment.amount),
                              else_=-ResellerPayment.amount)
    reseller_expected = {rid: float(total or 0) for rid, total in db.session.query(
        ResellerPayment.reseller_id, func.sum(reseller_effect)
    ).filter(ResellerPayment.tenant_id == tid).group_by(ResellerPayment.reseller_id).all()}

    # Suppliers: credit purchases add to what is owed; payments reduce it.
    supplier_expected = {sid: float(total or 0) for sid, total in db.session.query(
        Expense.supplier_id, func.sum(Expense.amount)
    ).filter(Expense.tenant_id == tid, Expense.is_credit.is_(True), Expense.supplier_id.isnot(None)
             ).group_by(Expense.supplier_id).all()}
    for sid, total in db.session.query(SupplierPayment.supplier_id, func.sum(SupplierPayment.amount)).filter(
            SupplierPayment.tenant_id == tid).group_by(SupplierPayment.supplier_id).all():
        supplier_expected[sid] = supplier_expected.get(sid, 0.0) - float(total or 0)

    # Employees: salary and bonus add to what is owed, deductions and payments reduce it.
    charge_effect = db.case((SalaryCharge.type == 'deduction', -SalaryCharge.amount), else_=SalaryCharge.amount)
    employee_expected = {eid: float(total or 0) for eid, total in db.session.query(
        SalaryCharge.employee_id, func.sum(charge_effect)
    ).filter(SalaryCharge.tenant_id == tid).group_by(SalaryCharge.employee_id).all()}
    for model, col, when in ((Expense, Expense.employee_id, Expense.is_credit.isnot(True)),
                             (SalaryPayment, SalaryPayment.employee_id, db.true())):
        for eid, total in db.session.query(col, func.sum(model.amount)).filter(
                model.tenant_id == tid, col.isnot(None), when).group_by(col).all():
            employee_expected[eid] = employee_expected.get(eid, 0.0) - float(total or 0)

    # Payments given back for more than was received (refund rows name their
    # original in the server-written reason).
    refunded = {reason: float(total or 0) for reason, total in db.session.query(
        Payment.reason, func.sum(Payment.amount)
    ).filter(Payment.tenant_id == tid, Payment.is_refund.is_(True), Payment.paid.is_(True)
             ).group_by(Payment.reason).all()}
    over_refunded = []
    if refunded:
        ids = [int(r.rsplit('#', 1)[1]) for r in refunded if r and r.rsplit('#', 1)[-1].isdigit()]
        for p in tenant_query(Payment).filter(Payment.id.in_(ids)).all() if ids else []:
            total = refunded.get(_refund_reason_for(p.id), 0.0)
            if total > float(p.amount) + _MONEY_EPS:
                over_refunded.append({'payment_id': p.id, 'customer_id': p.customer_id,
                                      'amount': float(p.amount), 'refunded': round(total, 4)})

    # Bills counted as income although nothing was collected (what moving a
    # customer onto a reseller used to leave behind).
    paid_without_money = [
        {'payment_id': p.id, 'customer_id': p.customer_id, 'amount': float(p.amount),
         'date': p.date.strftime('%Y-%m-%d') if p.date else None}
        for p in tenant_query(Payment).filter(
            Payment.paid.is_(True), Payment.is_gratis.isnot(True), Payment.is_refund.isnot(True),
            Payment.settled_from_credit.isnot(True), Payment.pre_payment.isnot(True),
            Payment.paid_at.is_(None), Payment.collected_at.is_(None), Payment.collected_amount == 0,
        ).order_by(Payment.id).all()]

    sections = {
        'customers': _balance_mismatches(customers, customer_expected,
                                         _logged_manual_adjustments(BalanceLog.customer_id)),
        'resellers': _balance_mismatches(tenant_query(Reseller).all(), reseller_expected,
                                         _logged_manual_adjustments(BalanceLog.reseller_id)),
        'suppliers': _balance_mismatches(tenant_query(Supplier).all(), supplier_expected,
                                         _logged_manual_adjustments(BalanceLog.supplier_id)),
        # Employee balances have no balance log, so manual edits can't be told apart.
        'employees': _balance_mismatches(tenant_query(Employee).all(), employee_expected, {}),
        'over_refunded_payments': over_refunded,
        'paid_without_money': paid_without_money,
    }
    return jsonify({
        'summary': {name: len(rows) for name, rows in sections.items()},
        'checked': {'customers': len(customers)},
        **sections,
    }), 200


def _financial_report_months(start_day, end_day):
    """{'YYYY-MM': {...}} -- the Finance page's cash-basis monthly income,
    expenses and profit (with the per-source split) for the current tenant,
    between two business-local days inclusive. Shared by the
    /api/reports/financial route and the books check (run_books_check), so
    the check compares against exactly the figure the page shows. Reads only.
    """
    start_date = datetime.combine(start_day, datetime.min.time())
    end_date = datetime.combine(end_day, datetime.min.time()).replace(hour=23, minute=59, second=59)

    # 1. Income: the one shared definition (see _customer_income_by_month).
    income_query = [SimpleNamespace(month=month, total=total)
                    for month, total in _customer_income_by_month(start_day, end_day).items()]

    # 2. Expenses (direct non-credit, not a payroll payment). employee_id
    # being set is what identifies a payroll expense -- not the category
    # name -- so this keeps working even if "Payroll" gets renamed.
    expense_query = db.session.query(
        month_key(Expense.date).label('month'),
        func.sum(Expense.amount).label('total')
    ).filter(
        Expense.tenant_id == current_tenant_id(),
        Expense.is_credit == False,
        Expense.employee_id.is_(None),
        Expense.date >= start_date,
        Expense.date <= end_date
    ).group_by('month').all()

    # 2b. Payroll payments recorded as Expense rows (see record_employee_payment)
    payroll_expense_query = db.session.query(
        month_key(Expense.date).label('month'),
        func.sum(Expense.amount).label('total')
    ).filter(
        Expense.tenant_id == current_tenant_id(),
        Expense.is_credit == False,
        Expense.employee_id.isnot(None),
        Expense.date >= start_date,
        Expense.date <= end_date
    ).group_by('month').all()

    # 3. Supplier cash payments
    sp_query = db.session.query(
        month_key(SupplierPayment.payment_date).label('month'),
        func.sum(SupplierPayment.amount).label('total')
    ).filter(
        SupplierPayment.tenant_id == current_tenant_id(),
        SupplierPayment.payment_date >= start_date,
        SupplierPayment.payment_date <= end_date
    ).group_by('month').all()

    # 4. Legacy salary payments predating Expense-based payroll -- still
    # counted so historical months don't lose their payroll expense.
    sal_query = db.session.query(
        month_key(SalaryPayment.payment_date).label('month'),
        func.sum(SalaryPayment.amount).label('total')
    ).filter(
        SalaryPayment.tenant_id == current_tenant_id(),
        SalaryPayment.payment_date >= start_date,
        SalaryPayment.payment_date <= end_date
    ).group_by('month').all()

    # 4b. Reseller collections (income) and upstream top-ups (cost).
    reseller_income = _reseller_income_by_month(start_day, end_day)
    upstream_cost = _upstream_cost_by_month(start_day, end_day)

    # Combine results
    months_set = set(
        [row.month for row in income_query] + [row.month for row in expense_query]
        + [row.month for row in payroll_expense_query]
        + [row.month for row in sp_query] + [row.month for row in sal_query]
        + list(reseller_income.keys()) + list(upstream_cost.keys())
    )

    monthly_data_dict = {m: {
        'month': m, 'income': 0.0, 'expenses': 0.0, 'profit': 0.0,
        # Same total as `expenses`, split by source -- previously computed
        # here and immediately discarded once summed together.
        'expenses_manual': 0.0, 'expenses_supplier': 0.0, 'expenses_payroll': 0.0,
        'expenses_upstream': 0.0, 'income_customers': 0.0, 'income_resellers': 0.0
    } for m in months_set}

    for m, total in reseller_income.items():
        monthly_data_dict[m]['income'] += total
        monthly_data_dict[m]['income_resellers'] += total

    for m, total in upstream_cost.items():
        monthly_data_dict[m]['expenses'] += total
        monthly_data_dict[m]['expenses_upstream'] += total

    for row in income_query:
        monthly_data_dict[row.month]['income'] += float(row.total or 0)
        monthly_data_dict[row.month]['income_customers'] += float(row.total or 0)

    for row in expense_query:
        monthly_data_dict[row.month]['expenses'] += float(row.total or 0)
        monthly_data_dict[row.month]['expenses_manual'] += float(row.total or 0)

    for row in sp_query:
        monthly_data_dict[row.month]['expenses'] += float(row.total or 0)
        monthly_data_dict[row.month]['expenses_supplier'] += float(row.total or 0)

    for row in payroll_expense_query:
        monthly_data_dict[row.month]['expenses'] += float(row.total or 0)
        monthly_data_dict[row.month]['expenses_payroll'] += float(row.total or 0)

    for row in sal_query:
        monthly_data_dict[row.month]['expenses'] += float(row.total or 0)
        monthly_data_dict[row.month]['expenses_payroll'] += float(row.total or 0)

    for data in monthly_data_dict.values():
        data['profit'] = data['income'] - data['expenses']
    return monthly_data_dict


@app.route('/api/reports/financial', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_financial_report():
    """
    Get Income, Expenses, and Profit aggregated by month for a given date range.
    """
    try:
        start_date_str = request.args.get('start_date')
        end_date_str = request.args.get('end_date')

        if not start_date_str or not end_date_str:
            return jsonify({'error': 'start_date and end_date are required'}), 400

        # Whole business-local days, start to end inclusive. The typed-date
        # columns below (expense / supplier-payment dates) are filtered on the
        # same calendar days.
        start_day, end_day = _report_days(start_date_str, end_date_str)
        start_date = datetime.combine(start_day, datetime.min.time())
        end_date = datetime.combine(end_day, datetime.min.time()).replace(hour=23, minute=59, second=59)

        # 1-4b. Income, expenses and profit per month: the one shared definition.
        monthly_data_dict = _financial_report_months(start_day, end_day)

        # 5. Logged estimated profit -- lazily backfill the current month if it's
        # in range and hasn't been computed yet (no event/daily-job tick reached
        # it yet), so the current month is never blank.
        current_month = _tenant_today().strftime('%Y-%m')
        start_month = start_date.strftime('%Y-%m')
        end_month = end_date.strftime('%Y-%m')
        if start_month <= current_month <= end_month:
            if not MonthlyProfitEstimate.query.filter_by(
                tenant_id=current_tenant_id(), month=current_month
            ).first():
                recalculate_estimated_profit(current_tenant_id())

        estimate_query = MonthlyProfitEstimate.query.filter(
            MonthlyProfitEstimate.tenant_id == current_tenant_id(),
            MonthlyProfitEstimate.month >= start_month,
            MonthlyProfitEstimate.month <= end_month
        ).all()
        estimate_data = {e.month: e.estimated_profit for e in estimate_query}
        estimate_payroll_data = {e.month: float(e.estimated_payroll or 0) for e in estimate_query}

        for m in estimate_data:
            monthly_data_dict.setdefault(m, {
                'month': m, 'income': 0.0, 'expenses': 0.0, 'profit': 0.0,
                'expenses_manual': 0.0, 'expenses_supplier': 0.0, 'expenses_payroll': 0.0,
                'expenses_upstream': 0.0, 'income_customers': 0.0, 'income_resellers': 0.0})
        months_set = set(monthly_data_dict)

        monthly_data = []
        total_income = 0.0
        total_expenses = 0.0
        total_expenses_manual = 0.0
        total_expenses_supplier = 0.0
        total_expenses_payroll = 0.0
        total_expenses_upstream = 0.0
        total_income_customers = 0.0
        total_income_resellers = 0.0
        total_estimated_profit = 0.0
        total_estimated_payroll = 0.0
        total_variance = 0.0

        for m in sorted(months_set):
            data = monthly_data_dict[m]
            data['profit'] = data['income'] - data['expenses']

            estimated_profit = estimate_data.get(m)
            data['estimated_profit'] = estimated_profit
            data['estimated_payroll'] = estimate_payroll_data.get(m)
            data['variance'] = (data['profit'] - estimated_profit) if estimated_profit is not None else None

            monthly_data.append(data)

            total_income += data['income']
            total_expenses += data['expenses']
            total_expenses_manual += data['expenses_manual']
            total_expenses_supplier += data['expenses_supplier']
            total_expenses_payroll += data['expenses_payroll']
            total_expenses_upstream += data['expenses_upstream']
            total_income_customers += data['income_customers']
            total_income_resellers += data['income_resellers']
            if estimated_profit is not None:
                total_estimated_profit += estimated_profit
                total_estimated_payroll += data['estimated_payroll'] or 0.0
                total_variance += data['variance']

        total_profit = total_income - total_expenses
        _reporting_settings = tenant_query(BusinessSettings).first()

        return jsonify({
            'monthly_data': monthly_data,
            # See docs/superpowers/specs/2026-08-27-multi-currency-accounting-design.md
            # -- all totals above are already converted into this currency.
            'currency': (_reporting_settings.reporting_currency if _reporting_settings else 'USD'),
            'totals': {
                'income': total_income,
                'expenses': total_expenses,
                'expenses_manual': total_expenses_manual,
                'expenses_supplier': total_expenses_supplier,
                'expenses_payroll': total_expenses_payroll,
                'expenses_upstream': total_expenses_upstream,
                'income_customers': total_income_customers,
                'income_resellers': total_income_resellers,
                'profit': total_profit,
                'estimated_profit': total_estimated_profit,
                'estimated_payroll': total_estimated_payroll,
                'variance': total_variance
            }
        }), 200

    except Exception as e:
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


# Graceful shutdown handler
def signal_handler(sig, frame):
    print('\nShutting down gracefully...')
    sys.exit(0)

# Register signal handlers
signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)

@app.route('/manifest.json')
def serve_manifest():
    # Public endpoint (fetched by the browser with no auth) -> cannot be tenant-scoped.
    # Serve a generic servicesBills PWA manifest; per-tenant branding is applied in-app.
    manifest = {
        "short_name": "servicesBills",
        "name": "servicesBills",
        "icons": [
            {"src": "/logo192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/logo512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
        "start_url": ".",
        "display": "standalone",
        "theme_color": "#000000",
        "background_color": "#ffffff",
    }
    response = jsonify(manifest)
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return response


# --- Reseller API Endpoints ---


@app.route('/api/resellers/<int:reseller_id>/history', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_reseller_history(reseller_id):
    reseller = tenant_query(Reseller).filter_by(id=reseller_id).first()
    if not reseller:
        return jsonify({'message': 'Reseller not found'}), 404

    payments = tenant_query(ResellerPayment).filter_by(reseller_id=reseller_id).order_by(ResellerPayment.date.desc()).all()
    result = [p.to_dict() for p in payments]
    return jsonify(result), 200

@app.route('/api/resellers/<int:reseller_id>/balance-log', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_reseller_balance_log(reseller_id):
    if not tenant_query(Reseller).filter_by(id=reseller_id).first():
        return jsonify({'message': 'Reseller not found'}), 404
    logs = tenant_query(BalanceLog).filter_by(reseller_id=reseller_id).order_by(
        BalanceLog.created_at.desc(), BalanceLog.id.desc()).all()
    return jsonify([l.to_dict() for l in logs]), 200


_AUDIT_PARTY_MODELS = {
    'customer': Customer, 'reseller': Reseller, 'supplier': Supplier,
    'employee': Employee, 'upstream': UpstreamProvider,
}


@app.route('/api/audit-log', methods=['GET'])
@jwt_required()
@admin_required()
def get_audit_log():
    """History of every financial create / edit / delete (admin only), newest
    first. Filters: entity, entity_id, action, user, party_type + party_id,
    start_date / end_date (business-local days, inclusive). Paged."""
    q = tenant_query(AuditLog)
    entity = request.args.get('entity')
    if entity:
        q = q.filter(AuditLog.entity == entity)
    entity_id = request.args.get('entity_id', type=int)
    if entity_id is not None:
        q = q.filter(AuditLog.entity_id == entity_id)
    action = request.args.get('action')
    if action:
        q = q.filter(AuditLog.action == action)
    user = (request.args.get('user') or '').strip()
    if user == 'system':
        q = q.filter(AuditLog.changed_by.is_(None))
    elif user:
        q = q.filter(AuditLog.changed_by == user)
    party_type = request.args.get('party_type')
    party_id = request.args.get('party_id', type=int)
    if party_type and party_id is not None:
        q = q.filter(AuditLog.party_type == party_type, AuditLog.party_id == party_id)
    try:
        start_day, end_day = _report_days(request.args.get('start_date'), request.args.get('end_date'))
    except ValueError:
        return jsonify({'error': 'Invalid date.'}), 400
    since, until = _instant_bounds(start_day, end_day)
    if since is not None:
        q = q.filter(AuditLog.created_at >= since)
    if until is not None:
        q = q.filter(AuditLog.created_at < until)

    page = max(request.args.get('page', 1, type=int) or 1, 1)
    per_page = min(max(request.args.get('per_page', 50, type=int) or 50, 1), 200)
    total = q.count()
    rows = q.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).offset(
        (page - 1) * per_page).limit(per_page).all()

    # Names of the accounts the rows belong to, one query per party type.
    wanted = {}
    for r in rows:
        if r.party_type in _AUDIT_PARTY_MODELS and r.party_id is not None:
            wanted.setdefault(r.party_type, set()).add(r.party_id)
    names = {}
    for ptype, ids in wanted.items():
        model = _AUDIT_PARTY_MODELS[ptype]
        for pid, name in tenant_query(model).filter(model.id.in_(ids)).with_entities(model.id, model.name):
            names[(ptype, pid)] = name
    items = []
    for r in rows:
        d = r.to_dict()
        d['party_name'] = names.get((r.party_type, r.party_id))
        items.append(d)
    users = [u for (u,) in tenant_query(AuditLog).with_entities(AuditLog.changed_by).distinct() if u]
    return jsonify({'items': items, 'total': total, 'page': page, 'per_page': per_page,
                    'users': sorted(users)}), 200


@app.route('/api/customer-form-options', methods=['GET'])
@jwt_required()
@subscription_desk_required()
def get_customer_form_options():
    """Id/name pickers for the Subscriptions add/edit customer forms. Open to
    the cashier role; the full /api/resellers, /api/upstream-providers and
    /api/network-devices lists stay admin/finance because they also carry
    balances and portal/device details."""
    return jsonify({
        'resellers': [{'id': r.id, 'name': r.name}
                      for r in tenant_query(Reseller).order_by(Reseller.name).all()],
        'upstream_providers': [{'id': p.id, 'name': p.name}
                               for p in tenant_query(UpstreamProvider).order_by(UpstreamProvider.name).all()],
        'network_devices': [{'id': d.id, 'name': d.name, 'device_type': d.device_type}
                            for d in tenant_query(NetworkDevice).order_by(NetworkDevice.name).all()],
    }), 200


@app.route('/api/resellers', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_resellers():
    resellers = tenant_query(Reseller).all()
    customers_by_reseller = _customer_ids_by_parent(Customer.reseller_id, [r.id for r in resellers])
    result = []
    for r in resellers:
        data = r.to_dict()
        data['customers'] = customers_by_reseller.get(r.id, [])
        result.append(data)
    return jsonify(result), 200


def _customer_ids_by_parent(parent_column, parent_ids):
    customers_by_parent = {}
    if parent_ids:
        # Parent IDs already come from the tenant-scoped listing. Match the
        # relationship's foreign-key lookup, including legacy assignments.
        rows = db.session.query(parent_column, Customer.id).filter(
            parent_column.in_(parent_ids)
        ).order_by(Customer.id)
        for parent_id, customer_id in rows:
            customers_by_parent.setdefault(parent_id, []).append(customer_id)
    return customers_by_parent


@app.route('/api/resellers', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
def create_reseller():
    data = request.json
    try:
        new_reseller = Reseller(
            name=data['name'],
            phone=data['phone'],
            type=data['type'], # 'type1' or 'type2'
            balance=float(data.get('balance', 0.0))
        )
        db.session.add(new_reseller)
        if new_reseller.balance:
            _ledger_note_manual(new_reseller, 'reseller', new_reseller.balance,
                                f"Opening balance: reseller {new_reseller.name}")
        db.session.commit()
        return jsonify({'message': 'Reseller created successfully!', 'reseller': new_reseller.to_dict()}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/resellers/<int:reseller_id>', methods=['PUT'])
@jwt_required()
@admin_or_finance_required()
def update_reseller(reseller_id):
    data = request.json
    reseller = tenant_query(Reseller).filter_by(id=reseller_id).first()
    if not reseller:
        return jsonify({'message': 'Reseller not found!'}), 404
    try:
        reseller.name = data.get('name', reseller.name)
        reseller.phone = data.get('phone', reseller.phone)
        reseller.type = data.get('type', reseller.type)
        if 'balance' in data:
            _adjust_balance(reseller, 'reseller', data['balance'], data)
        db.session.commit()
        return jsonify({'message': 'Reseller updated successfully!', 'reseller': reseller.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/resellers/<int:reseller_id>/add_credit', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@no_double_submit
def add_reseller_credit(reseller_id):
    data = request.json
    reseller = tenant_query(Reseller).filter_by(id=reseller_id).first()
    if not reseller:
        return jsonify({'message': 'Reseller not found!'}), 404
    
    try:
        amount = _parse_positive_amount(data.get('amount'), 'Amount')
    except ValueError:  # missing, not a number, NaN/inf, zero or negative
        return jsonify({'error': 'Amount must be positive'}), 400

    try:
        reseller.balance += amount
        new_payment = ResellerPayment(
            reseller_id=reseller.id,
            amount=amount,
            type='credit_added',
            description=data.get('description', 'Manual credit addition')
        )
        db.session.add(new_payment)
        db.session.commit()

        send_reseller_whatsapp(
            reseller.tenant_id, reseller.id, reseller.name, reseller.phone,
            'reseller_credit_added', {'amount': amount, 'balance': reseller.balance})

        return jsonify({'message': 'Credit added successfully!', 'reseller': reseller.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/resellers/<int:reseller_id>/apply_discount', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@no_double_submit
def apply_reseller_discount(reseller_id):
    data = request.json
    reseller = tenant_query(Reseller).filter_by(id=reseller_id).first()
    if not reseller:
        return jsonify({'message': 'Reseller not found!'}), 404
    
    try:
        amount = _parse_positive_amount(data.get('amount'), 'Amount')
    except ValueError:  # missing, not a number, NaN/inf, zero or negative
        return jsonify({'error': 'Amount must be positive'}), 400

    try:
        reseller.balance -= amount
        new_payment = ResellerPayment(
            reseller_id=reseller.id,
            amount=amount,
            type='discount_applied',
            description=data.get('description', f'Discount applied')
        )
        db.session.add(new_payment)
        db.session.commit()

        send_reseller_whatsapp(
            reseller.tenant_id, reseller.id, reseller.name, reseller.phone,
            'reseller_discount_applied', {'amount': amount, 'balance': reseller.balance})

        return jsonify({'message': 'Discount applied successfully!', 'reseller': reseller.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/resellers/<int:reseller_id>/collect_payment', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@no_double_submit
def collect_reseller_payment(reseller_id):
    data = request.json
    reseller = tenant_query(Reseller).filter_by(id=reseller_id).first()
    if not reseller:
        return jsonify({'message': 'Reseller not found!'}), 404
    
    try:
        amount = _parse_positive_amount(data.get('amount'), 'Amount')
    except ValueError:  # missing, not a number, NaN/inf, zero or negative
        return jsonify({'error': 'Amount must be positive'}), 400

    closed = _assert_day_open(_tenant_today())
    if closed:
        return closed

    try:
        reseller.balance -= amount
        new_payment = ResellerPayment(
            reseller_id=reseller.id,
            amount=amount,
            type='payment_received',
            description=data.get('description', 'Payment received'),
            paid_via=_paid_via(data)
        )
        db.session.add(new_payment)
        db.session.commit()

        send_reseller_whatsapp(
            reseller.tenant_id, reseller.id, reseller.name, reseller.phone,
            'reseller_payment_collected', {'amount': amount, 'balance': reseller.balance})

        return jsonify({'message': 'Payment collected successfully!', 'reseller': reseller.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400



# --- Upstream Providers (bridged RADIUS subresellers) & Mikrotik Servers
# (self-hosted local PPPoE) -- see
# docs/superpowers/specs/2026-08-12-network-enforcement-design.md. A tenant only
# ever uses one of the two, per BusinessSettings.network_mode; nothing here
# forces either on a tenant who leaves network_mode at 'none'.

@app.route('/api/upstream-providers', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
@require_module('upstream_sync')
def get_upstream_providers():
    providers = tenant_query(UpstreamProvider).order_by(UpstreamProvider.name).all()
    customers_by_provider = _customer_ids_by_parent(Customer.upstream_provider_id, [p.id for p in providers])
    result = []
    for p in providers:
        data = p.to_dict()
        data['customers'] = customers_by_provider.get(p.id, [])
        result.append(data)
    return jsonify(result), 200

@app.route('/api/upstream-providers', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('upstream_sync')
def create_upstream_provider():
    data = request.json
    try:
        provider = UpstreamProvider(
            name=data['name'],
            product=data.get('product', 'manual'),
            portal_url=data.get('portal_url') or None,
            portal_username=data.get('portal_username') or None,
            portal_password=data.get('portal_password') or None,
            balance=float(data.get('balance', 0.0)),
            status=data.get('status', 'active'),
        )
        db.session.add(provider)
        if provider.balance:
            _ledger_note_manual(provider, 'upstream', provider.balance,
                                f"Opening balance: upstream provider {provider.name}")
        db.session.commit()
        return jsonify({'message': 'Upstream provider created successfully!', 'provider': provider.to_dict()}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/upstream-providers/<int:provider_id>', methods=['PUT'])
@jwt_required()
@admin_or_finance_required()
@require_module('upstream_sync')
def update_upstream_provider(provider_id):
    data = request.json
    provider = tenant_query(UpstreamProvider).filter_by(id=provider_id).first()
    if not provider:
        return jsonify({'message': 'Upstream provider not found!'}), 404
    try:
        account = (provider.product, provider.portal_url, provider.portal_username)
        provider.name = data.get('name', provider.name)
        provider.product = data.get('product', provider.product)
        if 'portal_url' in data:
            provider.portal_url = data['portal_url'] or None
        if 'portal_username' in data:
            provider.portal_username = data['portal_username'] or None
        # Leave the stored password unchanged unless a new one is actually
        # provided -- the edit form never pre-fills this field.
        if data.get('portal_password'):
            provider.portal_password = data['portal_password']
        if 'status' in data:
            provider.status = data['status']
        if 'balance' in data:
            _adjust_balance(provider, 'upstream', data['balance'], data)
        if account != (provider.product, provider.portal_url, provider.portal_username):
            upstream_costs.forget_read(sys.modules[__name__], provider)
        db.session.commit()
        return jsonify({'message': 'Upstream provider updated successfully!', 'provider': provider.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/upstream-providers/<int:provider_id>', methods=['DELETE'])
@jwt_required()
@admin_or_finance_required()
@require_module('upstream_sync')
def delete_upstream_provider(provider_id):
    try:
        provider = tenant_query(UpstreamProvider).filter_by(id=provider_id).first()
        if not provider:
            return jsonify({'message': 'Upstream provider not found!'}), 404

        if tenant_query(Customer).filter_by(upstream_provider_id=provider.id).first():
            return jsonify({'error': 'Cannot delete a provider with customers linked to it.'}), 400
        if tenant_query(UpstreamProviderPayment).filter_by(upstream_provider_id=provider.id).first():
            return jsonify({'error': 'Cannot delete a provider with existing ledger history.'}), 400

        upstream_costs.forget_read(sys.modules[__name__], provider)
        db.session.delete(provider)
        db.session.commit()
        return jsonify({'message': 'Upstream provider deleted successfully!'}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/upstream-providers/<int:provider_id>/history', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
@require_module('upstream_sync')
def get_upstream_provider_history(provider_id):
    provider = tenant_query(UpstreamProvider).filter_by(id=provider_id).first()
    if not provider:
        return jsonify({'message': 'Upstream provider not found!'}), 404

    payments = tenant_query(UpstreamProviderPayment).filter_by(upstream_provider_id=provider_id).order_by(UpstreamProviderPayment.date.desc()).all()
    return jsonify([p.to_dict() for p in payments]), 200

@app.route('/api/upstream-providers/<int:provider_id>/topup', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('upstream_sync')
@no_double_submit
def topup_upstream_provider(provider_id):
    """Manual prepaid-credit top-up -- decreases balance, the same direction the
    real portal's own balance figure moves when the tenant pays the upstream."""
    data = request.json
    provider = tenant_query(UpstreamProvider).filter_by(id=provider_id).first()
    if not provider:
        return jsonify({'message': 'Upstream provider not found!'}), 404

    try:
        amount = _parse_positive_amount(data.get('amount'), 'Amount')
    except ValueError:  # missing, not a number, NaN/inf, zero or negative
        return jsonify({'error': 'Amount must be positive'}), 400

    closed = _assert_day_open(_tenant_today())
    if closed:
        return closed

    try:
        provider.balance += amount
        db.session.add(UpstreamProviderPayment(
            upstream_provider_id=provider.id,
            amount=amount,
            type='balance_topup',
            paid_via=_paid_via(data),
            description=data.get('description', 'Manual balance top-up')
        ))
        db.session.commit()
        return jsonify({'message': 'Top-up recorded successfully!', 'provider': provider.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/upstream-providers/<int:provider_id>/renewal-cost', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('upstream_sync')
@no_double_submit
def record_upstream_renewal_cost(provider_id):
    """Manual record of what a customer's renewal cost upstream -- how the
    tenant tracks real per-customer cost until portal automation exists."""
    data = request.json
    provider = tenant_query(UpstreamProvider).filter_by(id=provider_id).first()
    if not provider:
        return jsonify({'message': 'Upstream provider not found!'}), 404

    customer_id = data.get('customer_id')
    if not customer_id:
        return jsonify({'error': 'customer_id is required'}), 400
    customer = tenant_query(Customer).filter_by(id=customer_id).first()
    if not customer:
        return jsonify({'message': 'Customer not found!'}), 404

    try:
        amount = _parse_positive_amount(data.get('amount'), 'Amount')
    except ValueError:  # missing, not a number, NaN/inf, zero or negative
        return jsonify({'error': 'Amount must be positive'}), 400

    try:
        provider.balance -= amount
        db.session.add(UpstreamProviderPayment(
            upstream_provider_id=provider.id,
            customer_id=customer.id,
            amount=amount,
            type='renewal_cost',
            description=data.get('description', f'Renewal cost for {customer.name}')
        ))
        db.session.commit()
        return jsonify({'message': 'Renewal cost recorded successfully!', 'provider': provider.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


# --- Correcting reseller entries and upstream entries -------------------------
# Same rules as supplier payments (update_supplier_payment): admin only, the
# day lock applies to entries that moved money, and the party's balance moves
# by the difference so it ends where it would have been had the entry been
# typed correctly the first time. Every change lands in the audit log.

# How each entry type moved its party's balance when it was recorded.
_RESELLER_ENTRY_SIGN = {'credit_added': 1, 'payment_received': -1, 'discount_applied': -1, 'payment_collected': -1}
_UPSTREAM_ENTRY_SIGN = {'balance_topup': 1, 'renewal_cost': -1}
# Entry types where cash or Whish actually moved (so the day lock applies).
_MONEY_ENTRY_TYPES = {'payment_received', 'payment_collected', 'balance_topup'}


def _correct_ledger_entry(party, entry, sign_by_type, label):
    """Edit (PUT) or remove (DELETE) one reseller / upstream entry and move the
    party's balance to match. Returns a Flask response."""
    if 'admin' not in _jwt_roles():
        return jsonify({'error': f'Only an administrator can change a recorded {label} entry.'}), 403
    sign = sign_by_type.get(entry.type)
    if sign is None:
        return jsonify({'error': f'A "{entry.type}" entry cannot be changed.'}), 400
    if entry.type in _MONEY_ENTRY_TYPES:
        closed = _assert_day_open(_inst_day(entry.date))
        if closed:
            return closed
    old_amount = float(entry.amount)
    try:
        if request.method == 'DELETE':
            _note_balance_reason(party, f"{entry.type.replace('_', ' ').capitalize()} deleted ({old_amount:.2f})")
            party.balance = float(party.balance or 0) - sign * old_amount
            db.session.delete(entry)
            db.session.commit()
            return jsonify({'message': 'Entry deleted.', label: party.to_dict()}), 200
        data = request.json or {}
        if 'amount' in data:
            try:
                new_amount = _parse_positive_amount(data['amount'])
            except ValueError as ve:
                return jsonify({'error': str(ve)}), 400
            if abs(new_amount - old_amount) >= 0.00005:
                _note_balance_reason(party, f"{entry.type.replace('_', ' ').capitalize()} edited: {old_amount:.2f} -> {new_amount:.2f}")
                party.balance = float(party.balance or 0) + sign * (new_amount - old_amount)
                entry.amount = new_amount
        if 'description' in data:
            entry.description = (data['description'] or '')[:200]
        if entry.type in _MONEY_ENTRY_TYPES:
            entry.paid_via = _paid_via(data, entry.paid_via)
        db.session.commit()
        return jsonify({'message': 'Entry updated.', label: party.to_dict(), 'entry': entry.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


@app.route('/api/resellers/<int:reseller_id>/entries/<int:entry_id>', methods=['PUT', 'DELETE'])
@jwt_required()
def correct_reseller_entry(reseller_id, entry_id):
    """Admin-only correction of a reseller-level entry (credit added, payment
    received, discount). Per-customer billing entries come from the billing
    cycle and are not edited here."""
    reseller = tenant_query(Reseller).filter_by(id=reseller_id).first()
    entry = tenant_query(ResellerPayment).filter_by(id=entry_id, reseller_id=reseller_id).first()
    if not reseller or not entry:
        return jsonify({'message': 'Entry not found!'}), 404
    if entry.customer_id is not None:
        return jsonify({'error': "This entry was created by a customer's billing and cannot be changed here."}), 400
    return _correct_ledger_entry(reseller, entry, _RESELLER_ENTRY_SIGN, 'reseller')


@app.route('/api/upstream-providers/<int:provider_id>/entries/<int:entry_id>', methods=['PUT', 'DELETE'])
@jwt_required()
@require_module('upstream_sync')
def correct_upstream_entry(provider_id, entry_id):
    """Admin-only correction of an upstream top-up or renewal cost."""
    provider = tenant_query(UpstreamProvider).filter_by(id=provider_id).first()
    entry = tenant_query(UpstreamProviderPayment).filter_by(id=entry_id, upstream_provider_id=provider_id).first()
    if not provider or not entry:
        return jsonify({'message': 'Entry not found!'}), 404
    return _correct_ledger_entry(provider, entry, _UPSTREAM_ENTRY_SIGN, 'provider')


# --- Read-only status sync against a customer's upstream portal account.
# Dispatches by UpstreamProvider.product: PROradius (Terra, Northern -- see
# docs/superpowers/specs/2026-08-22-upstream-status-sync-design.md) or
# Krypton (MyISP, Smart Networks, Wise-ISP -- see
# docs/superpowers/specs/2026-08-23-krypton-upstream-status-sync-design.md).
# Never clicks anything on the portal. _sync_customer_upstream_status_core
# and the semaphore it uses are defined earlier in this file, alongside the
# other scheduler jobs -- see the comment there for why.
@app.route('/api/customers/<int:customer_id>/upstream-status-sync', methods=['POST'])
@jwt_required()
@require_module('upstream_sync')
def sync_customer_upstream_status(customer_id):
    customer = tenant_query(Customer).filter_by(id=customer_id).first()
    if not customer:
        return jsonify({'message': 'Customer not found!'}), 404
    if not customer.upstream_provider_id or not customer.upstream_username:
        return jsonify({'error': 'Customer is not linked to an Upstream Provider.'}), 400
    provider = tenant_query(UpstreamProvider).filter_by(id=customer.upstream_provider_id).first()
    if not provider:
        return jsonify({'error': 'Linked Upstream Provider not found.'}), 404

    ok, result = _sync_customer_upstream_status_core(
        customer, provider, block=True, timeout=_UPSTREAM_SYNC_ACQUIRE_TIMEOUT_SECONDS)
    if not ok:
        return jsonify({'ok': False, 'error': result}), 502

    customer.upstream_last_status = result['status']
    if result['expiry'] is not None:
        customer.upstream_actual_expiry = result['expiry']
    customer.upstream_last_synced_at = datetime.utcnow()
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

    return jsonify({
        'ok': True,
        'upstream_last_status': customer.upstream_last_status,
        'upstream_actual_expiry': customer.upstream_actual_expiry.strftime('%Y-%m-%d') if customer.upstream_actual_expiry else None,
        'upstream_last_synced_at': customer.upstream_last_synced_at.strftime('%Y-%m-%d %H:%M:%S'),
        'upstream_drift': _compute_upstream_drift(customer),
    }), 200


NETWORK_DEVICE_TYPES = ('mikrotik_ccr', 'vsol_olt')


def _default_device_api_port(device_type, use_tls):
    if device_type == 'vsol_olt':
        return 161  # SNMP
    return 8729 if use_tls else 8728  # RouterOS API / API-SSL


def _resolve_parent_device_id(raw_parent_id, device_id=None):
    """Validate a proposed parent. Returns (parent_id_or_None, error_or_None).

    Guards three ways this can go wrong: a parent in someone else's tenant, a
    device parented to itself, and a cycle (which would make the tree builder
    recurse forever).
    """
    if raw_parent_id in (None, '', 0):
        return None, None
    try:
        parent_id = int(raw_parent_id)
    except (TypeError, ValueError):
        return None, 'parent_device_id must be an integer'
    if device_id is not None and parent_id == device_id:
        return None, 'A device cannot be its own parent'
    parent = tenant_query(NetworkDevice).filter_by(id=parent_id).first()
    if not parent:
        return None, 'parent_device_id does not match a device in this tenant'
    if device_id is not None:
        seen = set()
        cursor = parent
        while cursor is not None:
            if cursor.id == device_id:
                return None, 'That parent would create a cycle'
            if cursor.id in seen:
                break  # pre-existing loop in the data -- don't spin on it
            seen.add(cursor.id)
            cursor = tenant_query(NetworkDevice).filter_by(
                id=cursor.parent_device_id).first() if cursor.parent_device_id else None
    return parent_id, None


@app.route('/api/network-devices', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def get_network_devices():
    devices = tenant_query(NetworkDevice).order_by(NetworkDevice.name).all()
    return jsonify([d.to_dict() for d in devices]), 200

@app.route('/api/network-devices', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def create_network_device():
    data = request.json
    try:
        mode = _tenant_access_mode()
        if mode == 'agent':
            # The whole point of agent mode is that the cloud never holds a
            # device credential -- it lives only in agent.toml on the
            # on-prem box. A supplied password here is a client error, not
            # something to silently ignore: a user who typed one deserves to
            # be told it will not be stored, not to believe that it was.
            if data.get('password'):
                return jsonify({'error': 'In agent mode, device credentials belong in '
                                         "agent.toml on the on-prem agent, not in the "
                                         'cloud. Remove the password field.'}), 400
        elif not data.get('password'):
            return jsonify({'error': 'password is required'}), 400
        device_type = data.get('device_type')
        if device_type not in NETWORK_DEVICE_TYPES:
            return jsonify({'error': 'device_type is required and must be one of: '
                                     + ', '.join(NETWORK_DEVICE_TYPES)}), 400
        parent_id, parent_error = _resolve_parent_device_id(data.get('parent_device_id'))
        if parent_error:
            return jsonify({'error': parent_error}), 400
        use_tls = bool(data.get('use_tls', False))
        device = NetworkDevice(
            name=data['name'],
            host=data['host'],
            api_port=int(data.get('api_port') or _default_device_api_port(device_type, use_tls)),
            use_tls=use_tls,
            # An OLT has no username -- SNMP's only credential is the community
            # string, held in `password`. Default to '' so the NOT NULL holds.
            username=data.get('username') or '',
            password=data.get('password') or '',
            service_name=data.get('service_name') or None,
            status=data.get('status', 'active'),
            device_type=device_type,
            parent_device_id=parent_id,
        )
        db.session.add(device)
        db.session.commit()
        return jsonify({'message': 'Network device created successfully!', 'device': device.to_dict()}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/network-devices/<int:device_id>', methods=['PUT'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def update_network_device(device_id):
    data = request.json
    device = tenant_query(NetworkDevice).filter_by(id=device_id).first()
    if not device:
        return jsonify({'message': 'Network device not found!'}), 404
    try:
        if data.get('password') and _tenant_access_mode() == 'agent':
            # Same rule as create: in agent mode the cloud must never hold a
            # device credential, so reject rather than silently drop it.
            return jsonify({'error': 'In agent mode, device credentials belong in '
                                     "agent.toml on the on-prem agent, not in the "
                                     'cloud. Remove the password field.'}), 400
        device.name = data.get('name', device.name)
        device.host = data.get('host', device.host)
        # use_tls must land before the device_type block below computes a new
        # default port, since the CCR default depends on it.
        if 'use_tls' in data:
            device.use_tls = bool(data['use_tls'])
        device.username = data.get('username', device.username)
        device_type_changed = False
        if 'device_type' in data:
            if data['device_type'] not in NETWORK_DEVICE_TYPES:
                return jsonify({'error': 'device_type must be one of: '
                                         + ', '.join(NETWORK_DEVICE_TYPES)}), 400
            device_type_changed = data['device_type'] != device.device_type
            device.device_type = data['device_type']
        if 'api_port' in data:
            # An explicit port always wins, no matter where device_type/use_tls
            # fall in the request body -- a caller who states a port means it.
            device.api_port = int(data['api_port'])
        elif device_type_changed:
            # Retyping without an explicit port would otherwise leave the old
            # type's port stale (e.g. RouterOS 8728 on a device now reached by
            # SNMP), so reset to the new type's default. Uses device.use_tls,
            # which is already updated above to reflect this same request.
            device.api_port = _default_device_api_port(device.device_type, device.use_tls)
        if 'parent_device_id' in data:
            parent_id, parent_error = _resolve_parent_device_id(
                data['parent_device_id'], device_id=device.id)
            if parent_error:
                return jsonify({'error': parent_error}), 400
            device.parent_device_id = parent_id
        # Leave the stored password unchanged unless a new one is actually
        # provided -- the edit form never pre-fills this field.
        if data.get('password'):
            device.password = data['password']
        if 'service_name' in data:
            device.service_name = data['service_name'] or None
        if 'status' in data:
            device.status = data['status']
        db.session.commit()
        return jsonify({'message': 'Network device updated successfully!', 'device': device.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/network-devices/<int:device_id>', methods=['DELETE'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def delete_network_device(device_id):
    try:
        device = tenant_query(NetworkDevice).filter_by(id=device_id).first()
        if not device:
            return jsonify({'message': 'Network device not found!'}), 404
        # Carried over from the deleted delete_mikrotik_server: customers now
        # link to devices, and Postgres would reject the DELETE with a
        # ForeignKeyViolation that the bare `except` below turns into an
        # opaque 500. A named 400 tells the user what to actually do.
        linked = tenant_query(Customer).filter_by(network_device_id=device.id).first()
        if linked:
            return jsonify({'error': 'Cannot delete a device with customers linked '
                                     'to it. Unlink them first.'}), 400
        # Orphan rather than cascade: deleting the CCR must not silently take
        # the OLT with it, and the self-FK would otherwise refuse the delete.
        for child in tenant_query(NetworkDevice).filter_by(parent_device_id=device.id).all():
            child.parent_device_id = None
        db.session.delete(device)
        db.session.commit()
        return jsonify({'message': 'Network device deleted successfully!'}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/network-devices/<int:device_id>/check-now', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def check_network_device_now(device_id):
    device = tenant_query(NetworkDevice).filter_by(id=device_id).first()
    if not device:
        return jsonify({'message': 'Network device not found!'}), 404
    operation = 'olt_status' if device.device_type == 'vsol_olt' else 'device_health'
    job, error = _create_device_job(device, operation)
    if error:
        return jsonify({'ok': False, 'message': error, 'job_id': None,
                        'device': device.to_dict()}), 200
    return jsonify({'ok': True, 'message': None, 'job_id': job.id,
                    'device': device.to_dict()}), 200

@app.route('/api/network-devices/<int:device_id>/test-connection', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def test_network_device_connection(device_id):
    """Ask the device to prove it is reachable and the credential works.

    Goes through _create_device_job like every other device call, so it works
    identically in direct mode and through the on-prem agent. In direct mode
    the returned job is already terminal; in agent mode the caller polls it.
    """
    device = tenant_query(NetworkDevice).filter_by(id=device_id).first()
    if not device:
        return jsonify({'message': 'Network device not found!'}), 404
    job, error = _create_device_job(device, 'test_connection')
    if error:
        return jsonify({'ok': False, 'message': error, 'job_id': None,
                        'device': device.to_dict()}), 200
    return jsonify({'ok': True, 'message': None, 'job_id': job.id,
                    'device': device.to_dict()}), 200

@app.route('/api/network-devices/<int:device_id>/interface-labels', methods=['PATCH'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def set_network_device_interface_label(device_id):
    data = request.json
    device = tenant_query(NetworkDevice).filter_by(id=device_id).first()
    if not device:
        return jsonify({'message': 'Network device not found!'}), 404
    interface_name = data.get('interface_name')
    if not interface_name:
        return jsonify({'error': 'interface_name is required'}), 400
    labels = dict(device.interface_labels or {})
    label = data.get('label') or None
    if label:
        labels[interface_name] = label
    else:
        labels.pop(interface_name, None)
    device.interface_labels = labels
    db.session.commit()
    return jsonify({'device': device.to_dict()}), 200

def _latest_results_by_device(devices):
    """The newest completed job result for each device, enriched for display.

    The tree page renders this the moment it opens, so it never starts empty.
    Completed jobs already persist their full result and are retained for
    NETWORK_AGENT_JOB_RETENTION_DAYS, so this reads data that already exists
    rather than adding storage.

    Enrichment goes through the same helpers the job-poll endpoint uses --
    _resolve_onu_customers and _with_interface_labels -- so the shapes the
    page receives here and from polling a live job are identical, and both
    inherit those helpers' tolerance of malformed stored results.

    Issues one small query per device (ordered created_at desc, id desc,
    limited to 1) instead of pulling every 'done' job -- full result JSON
    included -- for the whole tenant across the retention window and
    reducing to one-per-device in Python. A tenant has a handful of devices,
    so a handful of single-row lookups beats loading a week of results to
    discard nearly all of them. Each query still goes through tenant_query,
    so tenant scoping stays doubly enforced (tenant_id filter plus the
    per-device filter), and the id DESC tiebreak is preserved: two jobs for
    one device can share a created_at at SQLite's resolution, and without it
    "newest" would be arbitrary.

    status == 'done' alone is not enough: a failed connector run is *also*
    stored as 'done' (both _create_device_job's direct-mode path and
    agent_post_result's failure branch set status='done', result=None,
    error=<message> when the check fails). Without the error/result filter
    below, the newest job after an outage-time failure would have
    result=None, and the tree would collapse to nothing with last_result_at
    advanced to the failure's timestamp -- exactly the opposite of the spec:
    a failed check must leave the last good cached tree on screen. Filtering
    on error IS NULL and result IS NOT NULL keeps only a genuinely
    successful, renderable result as "the cached one". The operation filter
    makes structural an invariant that otherwise holds only by accident:
    last_result_operation is documented as 'olt_status' | 'device_health' |
    null, but AGENT_OPERATIONS has three more values (test_connection,
    secret_status, active_session) and nothing else stops one of those jobs
    from being picked up here.
    """
    if not devices:
        return {}
    out = {}
    onu_customers = None
    for device in devices:
        job = (tenant_query(NetworkAgentJob)
               .filter(NetworkAgentJob.device_id == device.id,
                       NetworkAgentJob.status == 'done',
                       NetworkAgentJob.error.is_(None),
                       NetworkAgentJob.result.isnot(None),
                       NetworkAgentJob.operation.in_(('olt_status', 'device_health')))
               .order_by(NetworkAgentJob.created_at.desc(),
                         NetworkAgentJob.id.desc())
               .first())
        if job is None:
            continue
        result = job.result
        if job.operation == 'olt_status' and result:
            if isinstance(result, list) and onu_customers is None:
                onu_customers = _onu_customer_map()
            result = _resolve_onu_customers(result, onu_customers)
        elif job.operation == 'device_health':
            result = _with_interface_labels(job, {'result': result}).get('result')
        out[device.id] = {
            'operation': job.operation,
            'result': result,
            'at': job.finished_at.strftime('%Y-%m-%d %H:%M:%S') if job.finished_at else None,
        }
    return out


def _latest_locate_at_by_device(devices):
    """The finished_at of the newest completed 'cpe_locations' job per device --
    what the tree page compares a customer's onu_last_seen_at against to tell
    a placement confirmed in the most recent locate run from one merely
    remembered from an older one (see the design doc's "What the operator
    sees" section).

    Deliberately a second, separate lookup rather than widening
    _latest_results_by_device above: that function's operation/error/result
    filter defines what counts as *the cached tree result* (olt_status /
    device_health only, successful only), and a locate run is a different
    operation with a different meaning entirely -- widening that filter to
    admit it would blur what "the cached result" means for every other
    caller of that function. Same success-only filtering here, though, and
    for the same reason it matters there: a failed locate attempt didn't
    actually walk the OLT, so its finished_at must not be mistaken for the
    moment of a real (even if all-unmatched) locate.
    """
    if not devices:
        return {}
    out = {}
    for device in devices:
        job = (tenant_query(NetworkAgentJob)
               .filter(NetworkAgentJob.device_id == device.id,
                       NetworkAgentJob.status == 'done',
                       NetworkAgentJob.error.is_(None),
                       NetworkAgentJob.result.isnot(None),
                       NetworkAgentJob.operation == 'cpe_locations')
               .order_by(NetworkAgentJob.created_at.desc(),
                         NetworkAgentJob.id.desc())
               .first())
        if job is None or not job.finished_at:
            continue
        out[device.id] = job.finished_at.strftime('%Y-%m-%d %H:%M:%S')
    return out


def _compute_map_status(nodes, onu_status):
    """Colour every span on the geographic map from live ONU status.

    One rule, evaluated bottom-up:

        a node's subtree is ALIVE if it contains at least one online ONU,
        itself included;
        a node's subtree is KNOWN if it contains at least one ONU whose MAC
        appears in the OLT's data at all, online or offline.

    From which: a span is green if its child's subtree is alive, red if the
    subtree is known and not alive, and grey if nothing below it is known.

    The FAULT BOUNDARY is a red span whose parent node is still alive. That is
    the whole point of the feature: everything red below the boundary is
    consequence, not cause, so the boundary is the one span worth driving to.

    Deliberately does NOT read last_dereg_reason. Colour must depend only on
    status, because the scraped reason describes the *last* disconnection
    rather than the current one, is 'N/A' on at least some offline ONUs, and
    comes from a scrape that can fail -- any of which would turn a correct map
    into a wrong one if it were allowed to decide colour.

    Cycles are surfaced as `orphans`, never dropped: Tree v2 shipped a builder
    that silently discarded whole cyclic components, so a mis-parented run
    vanished from the page with no indication anything was missing.

    Unlike `_build_device_tree`, which promotes a cycle member so a healthy
    device below a broken parent link still renders, this function leaves
    the whole component `unknown` instead. Painting a subtree from an
    arbitrarily-chosen cycle member would render a healthy-looking region
    hanging off a parent link that is itself broken -- and on a map, that
    means drawing cable spans that may not physically exist. Reporting the
    component in `orphans` instead forces the bad parent link to be fixed
    before the map claims to know anything about what's below it.
    """
    by_id = {node.id: node for node in nodes}
    children_of = {}
    roots = []
    # Ascending id throughout, so set/dict iteration order cannot leak into
    # the response and make the payload differ between two identical calls.
    ordered = sorted(nodes, key=lambda n: n.id)
    for node in ordered:
        parent_id = node.parent_node_id
        if parent_id is None or parent_id == node.id or parent_id not in by_id:
            roots.append(node)
        else:
            children_of.setdefault(parent_id, []).append(node)

    # _compute_map_status is a public-shaped helper -- it takes whatever
    # {mac: status} mapping it's handed, not only the one this file happens
    # to build -- so this guard is defensive against a caller that passes
    # through a status the OLT scrape didn't actually report (e.g. 'N/A', ''
    # from a scrape hiccup). The current, sole caller (_map_onu_status)
    # already collapses every row to strictly 'online' or 'offline' before
    # onu_status is ever built, so today `own` here is only ever one of
    # those two values or None (a MAC absent from the walk); the malformed-
    # value case this guard exists for cannot actually reach it yet. Both
    # this and the node_status ONU branch below must still agree on the
    # rule, or a future non-normalising caller would produce a
    # self-contradictory payload (a red span next to a node whose own status
    # says 'unknown').
    KNOWN_ONU_STATUSES = ('online', 'offline')

    visited, alive, known = set(), {}, {}

    def walk(node):
        visited.add(node.id)
        own = None
        if node.kind == 'onu' and node.onu_mac:
            own = onu_status.get(_normalize_mac(node.onu_mac))
        node_alive = own == 'online'
        node_known = own in KNOWN_ONU_STATUSES
        for child in sorted(children_of.get(node.id, []), key=lambda n: n.id):
            if child.id in visited:
                # Unreachable by construction today: a node whose parent is
                # present in `by_id` is filed into children_of, never into
                # roots, so a cycle is never entered from the roots loop
                # below and this branch never fires. Kept so that a future
                # change to root selection cannot reintroduce an infinite
                # walk here.
                continue
            walk(child)
            node_alive = node_alive or alive[child.id]
            node_known = node_known or known[child.id]
        alive[node.id] = node_alive
        known[node.id] = node_known

    for root in roots:
        if root.id not in visited:
            walk(root)

    spans = []
    for node in ordered:
        parent_id = node.parent_node_id
        if (parent_id is None or parent_id == node.id
                or parent_id not in by_id or node.id not in alive):
            continue
        if alive[node.id]:
            status = 'green'
        elif known[node.id]:
            status = 'red'
        else:
            status = 'grey'
        spans.append({
            'parent_node_id': parent_id,
            'child_node_id': node.id,
            'status': status,
            'is_fault_boundary': status == 'red' and alive.get(parent_id, False),
        })

    node_status = {}
    for node in ordered:
        if node.id not in alive:
            node_status[node.id] = 'unknown'      # unreachable: a cycle member
        elif node.kind == 'onu':
            own = onu_status.get(_normalize_mac(node.onu_mac)) if node.onu_mac else None
            node_status[node.id] = own if own in KNOWN_ONU_STATUSES else 'unknown'
        elif alive[node.id]:
            node_status[node.id] = 'online'
        elif known[node.id]:
            node_status[node.id] = 'offline'
        else:
            node_status[node.id] = 'unknown'

    return {
        'spans': spans,
        'node_status': node_status,
        'orphans': sorted(n.id for n in nodes if n.id not in visited),
    }


def _build_device_tree(devices, latest_results=None, latest_locate_at=None):
    """Nest a flat device list by parent_device_id.

    Any device whose parent is missing (deleted, or another tenant's) is
    promoted to a root rather than dropped -- a broken link must not make
    hardware silently vanish from the page. The same guarantee has to hold
    for corrupted same-tenant links too: a device can name itself as its
    own parent, or two-or-more devices can point at each other in a cycle
    entirely within this tenant's data. (Task 3's cycle guard only runs at
    the API layer, and this project has documented drift between migration
    history and the real schema, plus rows written directly -- a same-
    tenant cycle is realistic, not theoretical.) No cycle member, nor a
    healthy device parented by one, is ever reachable from a real root, so
    a naive top-down walk starting only from roots would silently drop the
    whole component with no error -- exactly the "hardware vanishes" bug
    this function exists to prevent.

    To guarantee every device renders exactly once no matter how corrupt
    the parent links are: a self-parent is treated as a root; ids are
    tracked as they're visited while walking down from the real roots,
    and a child already visited is skipped rather than recursed into
    (this is what makes a cycle terminate instead of being walked
    forever); and afterwards, any device the walk never reached --
    necessarily a cycle member, or hanging off one -- is promoted to an
    additional root.

    That promotion must promote a genuine cycle *member*, never merely an
    unvisited device that happens to hang off one: a healthy device can
    have a lower id than the cycle it's parented by (e.g. an older device
    gets reparented onto a newer one via PUT), and naively promoting
    "lowest unvisited id" would promote that healthy device first,
    detaching it from its real parent -- it would render as a spurious
    root instead of nesting where its own data says it belongs. So for
    each still-unvisited device, in ascending id order, `_find_cycle_member`
    walks up its parent chain to find the id that repeats -- a real cycle
    member -- and that member is what gets promoted and rendered.
    Rendering from a cycle member reaches everything hanging off it too
    (via `children_of`), so the healthy device still ends up correctly
    nested. The ascending-id iteration order (and the `sorted(...,
    key=lambda d: d.id)` it uses) is what keeps the whole result
    deterministic across runs regardless of set/dict iteration order.
    """
    by_id = {d.id: d for d in devices}
    children_of = {}
    roots = []
    for device in devices:
        parent_id = device.parent_device_id
        if parent_id is None or parent_id == device.id or parent_id not in by_id:
            roots.append(device)
        else:
            children_of.setdefault(parent_id, []).append(device)

    visited = set()

    def node(device):
        visited.add(device.id)
        children = [
            node(child) for child in children_of.get(device.id, [])
            if child.id not in visited
        ]
        latest = (latest_results or {}).get(device.id) or {}
        return {**device.to_dict(),
                'last_result': latest.get('result'),
                'last_result_at': latest.get('at'),
                'last_result_operation': latest.get('operation'),
                # camelCase on purpose (unlike every other key here): a
                # frontend-only derived field with no DB column and no
                # to_dict() counterpart, read directly off this raw device
                # object by buildTopologyTree.js's deviceNode -- see that
                # file for how it's threaded down to mark remembered
                # placements.
                'lastLocateAt': (latest_locate_at or {}).get(device.id),
                'children': children}

    tree = [node(device) for device in roots]

    # Anything still unvisited only exists inside a same-tenant cycle (or
    # hangs off one) -- promote the cycle member itself (see docstring),
    # not the unvisited device as found. Recheck `visited` at each step
    # (not a snapshot taken before this loop): rendering one promoted
    # cycle member walks and marks its whole component -- cycle members
    # and any healthy devices hanging off them alike -- so later members
    # of that same component are skipped here rather than re-rendered as
    # a second, duplicate root.
    for device in sorted(devices, key=lambda d: d.id):
        if device.id in visited:
            continue
        cycle_member = _find_cycle_member(device, by_id)
        if cycle_member.id not in visited:
            tree.append(node(cycle_member))

    return tree


def _find_cycle_member(device, by_id):
    """Walk up `device`'s parent chain to find a genuine same-tenant cycle
    member.

    Only called from `_build_device_tree`'s second pass, on a device that
    is still unvisited after the first pass has rendered every real root's
    subtree. That chain can never reach a real root: if it did, rendering
    that root in the first pass would already have walked down through
    every link in the chain -- including this device -- via `children_of`,
    marking it visited. So the chain must instead loop back on some node
    already seen during *this* walk; that repeated id is a true cycle
    member, and it's what the caller should render from so that this
    device (and anything else hanging off the same cycle) ends up nested
    under it correctly instead of being promoted as a spurious root.

    Bounded to `len(by_id) + 1` steps so a bug elsewhere can never turn
    this into an infinite loop: with that many distinct ids in play, the
    walk must either repeat an id or fall off the map within that many
    hops. The off-the-map checks mirror the first pass's root test
    (`None` parent, self-parent, or a parent absent from `by_id`) and are
    unreachable in practice given the invariant above -- they exist only
    as a defensive fallback, not a path this function relies on.
    """
    seen = set()
    current = device
    for _ in range(len(by_id) + 1):
        if current.id in seen:
            return current
        seen.add(current.id)
        parent_id = current.parent_device_id
        if parent_id is None or parent_id == current.id or parent_id not in by_id:
            return current
        current = by_id[parent_id]
    return current


def _normalize_mac(mac):
    """Normalize a MAC for comparison, tolerant of separator style.

    Canonical values collapse to the colon-lowercase form, so a customer
    linked with hyphens still matches an ONU the OLT reports with colons.
    Anything that isn't a MAC keeps the old behaviour -- stripped and
    lowercased -- rather than collapsing to '', which would make two
    different malformed values compare equal to each other.

    A value that isn't a string -- e.g. an int, from a malformed agent
    payload where a colon-less MAC got parsed as a number -- normalizes to
    '' so it never matches a real MAC and never raises.
    """
    canonical = _canonical_mac(mac)
    if canonical:
        return canonical
    return mac.strip().lower() if isinstance(mac, str) else ''


def _onu_customer_map():
    """Project display fields once for all OLT results in this request."""
    rows = (tenant_query(Customer).with_entities(
        Customer.id, Customer.name, Customer.is_subscription_active,
        Customer.onu_mac_address, Customer.onu_last_seen_at)
        .filter(Customer.onu_mac_address.isnot(None)).all())
    matches = {}
    for customer in rows:
        key = _normalize_mac(customer.onu_mac_address)
        matches.setdefault(key, []).append({
            'id': customer.id,
            'name': customer.name,
            'is_subscription_active': bool(customer.is_subscription_active),
            'onu_mac_address': customer.onu_mac_address,
            'onu_last_seen_at': customer.onu_last_seen_at.strftime('%Y-%m-%d %H:%M:%S')
                if customer.onu_last_seen_at else None,
        })
    return matches


def _resolve_onu_customers(onus, customer_map=None):
    """Attach the customers sitting behind each ONU, matched on MAC.

    Many customers can share one ONU (transparent bridges), so this is a
    one-to-many attach, and an ONU with no match keeps an empty list rather
    than being filtered out. Matching is case-insensitive on both sides:
    the OLT connector happens to already lowercase every MAC it returns,
    but that's an invariant of a different module, so this function
    normalizes the ONU-side MAC itself rather than relying on it.

    Deliberately defensive, same reasoning as _with_interface_labels: this
    runs on a polling endpoint hit repeatedly by the browser, and agent-mode
    results are whatever JSON the on-prem agent posted (see
    agent_post_result), not something this endpoint can assume is
    well-formed even though results are now validated at the boundary --
    this is defence in depth for rows stored before that validation existed.
    A non-list `onus` (the whole stored result, not one entry) is handed
    back unchanged: there's nothing to enrich, and iterating it would raise.
    A malformed entry -- not a dict, or a dict with a missing or non-string
    'mac_address' -- is passed through rather than dropped or raising: it's
    still real hardware the tree should show the operator, it just can't be
    matched to a customer. A bad entry here must never turn every
    subsequent poll of that job into a 500.
    """
    if not isinstance(onus, list):
        return onus

    wanted = {_normalize_mac(onu.get('mac_address')) for onu in onus if isinstance(onu, dict)}
    matches = customer_map if customer_map is not None else (_onu_customer_map() if wanted else {})
    return [
        # Display keeps onu['mac_address'] exactly as reported; only the
        # lookup key is normalized. A non-dict entry is handed back verbatim,
        # exactly as _with_interface_labels does for a non-dict interface.
        {**onu, 'customers': matches.get(_normalize_mac(onu.get('mac_address')), [])}
        if isinstance(onu, dict) else onu
        for onu in onus
    ]


# Agent tokens are "<agent_id>.<secret>". The id half makes the lookup O(1)
# (a hash can't be searched for), the secret half is what's verified. Only
# the secret's hash is stored; the full token is shown once at creation.
#
# This is sha256, not bcrypt, and deliberately so -- do not "fix" it back.
# bcrypt (and other deliberately slow KDFs) exist to make brute-forcing a
# LOW-ENTROPY HUMAN PASSWORD expensive, by making each guess costly to check.
# secret is secrets.token_urlsafe(32): 256 bits of high-entropy randomness
# nobody is guessing character-by-character, so a slow KDF buys no security
# here -- it only taxes every legitimate call. Measured at ~226ms/verification
# at Flask-Bcrypt's default cost, that tax is severe: agent ids are small
# sequential integers, so an unauthenticated `Bearer 1.x` loop against
# /api/agent/jobs costs an attacker nothing per guess while saturating
# production's single synchronous gunicorn worker at only ~4 req/s -- and the
# legitimate agent's own 2s poll (see DEFAULT_POLL_SECONDS) would permanently
# burn 12-35% of that one worker on token verification alone, before any real
# work happens. A plain sha256 compared in constant time (hmac.compare_digest)
# costs microseconds either way, closing both problems, with no loss of
# security since the input is already uniformly random. User.password_hash
# (a human password) correctly keeps using bcrypt -- see User.set_password --
# this reasoning applies only to a high-entropy machine secret like this one.
def _issue_agent_token(agent):
    """Generate a fresh token for this agent and store its hash. Returns the
    token -- the only time it is ever available in plaintext. The caller
    commits."""
    secret = secrets.token_urlsafe(32)
    agent.token_hash = hashlib.sha256(secret.encode('utf-8')).hexdigest()
    return '{}.{}'.format(agent.id, secret)


def _authenticate_agent():
    """Resolve the NetworkAgent from the Authorization header, or None."""
    header = request.headers.get('Authorization', '')
    if not header.startswith('Bearer '):
        return None
    raw = header[len('Bearer '):].strip()
    agent_id, _, secret = raw.partition('.')
    # `agent_id.isdigit()` alone does not guarantee `int(agent_id)` succeeds:
    # isdigit() is true for non-ASCII Unicode digits (e.g. superscript '²',
    # which reaches here as a literal character because Werkzeug latin-1-
    # decodes headers) that int() cannot parse, and it is also true for
    # digit strings thousands of characters long, which trip CPython's
    # int-string conversion length guard. Requiring isascii() alongside
    # isdigit() restricts this to plain '0'-'9', and the length cap keeps the
    # value comfortably inside a normal id column (well under both that
    # CPython guard and the database driver's integer range) -- so a crafted
    # token like "².x" or a 5000-digit id fails the same "no such agent"
    # 401 as any other bad token instead of reaching int() and raising.
    if (not agent_id or not agent_id.isascii() or not agent_id.isdigit()
            or len(agent_id) > 15 or not secret):
        return None
    agent = db.session.get(NetworkAgent, int(agent_id))
    if not agent:
        return None
    computed = hashlib.sha256(secret.encode('utf-8')).hexdigest()
    try:
        if not hmac.compare_digest(agent.token_hash, computed):
            return None
    except TypeError:
        return None  # stored hash is malformed -- treat as no match
    return agent


def agent_token_required():
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            agent = _authenticate_agent()
            if not agent:
                return jsonify({'error': 'Invalid agent token'}), 401
            g.network_agent = agent
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def _complete_write_audit(job):
    """Resolve the NetworkWriteAudit paired with a write job going terminal.

    Must be called from EVERY terminal transition, not just the happy path:
    the job row is pruned after NETWORK_AGENT_JOB_RETENTION_DAYS and this row
    is what lasts. The 'queued' guard makes it idempotent, so a later
    reconciliation cannot overwrite an outcome already recorded.
    """
    if job.operation not in ('suspend_secret', 'unsuspend_secret'):
        return
    audit = NetworkWriteAudit.query.filter_by(
        job_id=job.id, tenant_id=job.tenant_id).first()
    if audit is not None and audit.outcome == 'queued':
        audit.outcome = 'ok' if job.error is None else 'failed'
        audit.message = job.error if job.error else (
            job.result if isinstance(job.result, str) else None)


def _note_late_agent_report(job, data):
    """Handle a write result POSTed for a job that is no longer 'claimed' --
    agent_post_result's 409 branch. Ordinary operation, not a broken agent:
    the agent claimed the job, performed the write on the router, and took
    longer than JOB_RESULT_TIMEOUT_SECONDS to report back, so a browser's poll
    already ran the job's lazy expiry (_expire_job_if_stale) and closed the
    job -- and, via _complete_write_audit, its paired audit row -- before this
    POST ever arrived. A duplicate POST for a job this endpoint already
    completed lands here the same way.

    Deliberately NOT another call to _complete_write_audit: that function is a
    one-shot, guarded by outcome == 'queued', because its job is to freeze the
    FIRST verdict this cloud reaches once a job goes terminal. By the time
    this runs, the audit row is already terminal -- and the agent is now
    reporting the one thing nobody watching the clock actually witnessed:
    what really happened at the router. Recording that as the new outcome
    would mean trusting a late claim from a process outside this
    application's trust boundary (see _validate_agent_result's docstring)
    over whatever this cloud already committed, on a row whose entire job is
    to be a trustworthy record months later -- and it would let one row's
    outcome flip more than once, exactly what the 'queued' guard exists to
    prevent. So the recorded outcome stays put, and this only appends a note:
    the agent reported back, after the fact, saying X. A human reading the
    row later sees both sides instead of a false confidence in either one.
    """
    if job.operation not in ('suspend_secret', 'unsuspend_secret'):
        return
    audit = NetworkWriteAudit.query.filter_by(
        job_id=job.id, tenant_id=job.tenant_id).first()
    if audit is None:
        return
    if isinstance(data, dict):
        reported = 'ok' if data.get('ok') else 'failure ({})'.format(
            data.get('error') or 'no error message given')
    else:
        reported = 'an unreadable payload'
    note = ("Agent reported back ({}) after this job had already left "
            "'claimed' (now '{}'); the outcome above reflects whichever "
            'transition closed the job first, not this later report.'
            ).format(reported, job.status)
    if audit.message and note in audit.message:
        # Already recorded. The agent does not retry a 4xx (see its run_once),
        # so a repeat means a duplicate POST rather than a new fact -- and
        # without this guard each one would append again, growing a single
        # Text value without bound on a row meant to be read months later.
        return
    audit.message = '{} -- {}'.format(audit.message, note) if audit.message else note


@app.route('/api/agent/jobs', methods=['GET'])
@limiter.limit("120 per minute")
@agent_token_required()
def agent_poll_job():
    """The agent's short-poll. Returns one pending job or 204.

    The agent MUST poll, not long-poll: production runs a single sync gunicorn
    worker, so holding this request open would freeze the whole application.

    Rate-limited (defence in depth, per IP): the real cost of an unauthorized
    request here is the token check in agent_token_required, which now runs
    at sha256 speed rather than bcrypt's -- see _issue_agent_token's comment
    -- but there is no reason to let a hammering client run this endpoint's
    query and commit on every request regardless. 120/min comfortably clears
    the legitimate agent's own rate (one poll every DEFAULT_POLL_SECONDS=2s,
    i.e. 30/min).
    """
    if not modules.is_enabled(db.session.get(Tenant, g.network_agent.tenant_id), 'network'):
        return modules.disabled_response('network')
    agent = g.network_agent
    agent.last_seen_at = datetime.utcnow()
    version = (request.headers.get('X-Agent-Version') or '')[:20]
    if version:
        agent.agent_version = version
    # Only overwritten when the header is present, matching agent_version
    # above. An agent that momentarily cannot read its own files sends nothing
    # rather than an empty value, and blanking a good previous reading over a
    # transient permissions problem would be worse than keeping it.
    fingerprint = (request.headers.get('X-Agent-Connectors') or '')[:MAX_CONNECTOR_FINGERPRINT_LENGTH]
    if fingerprint:
        agent.connector_fingerprint = fingerprint

    # Before choosing: a pending job older than JOB_CLAIM_TIMEOUT_SECONDS is
    # one the cloud already gave up on, so it must expire, not run late.
    _sweep_stale_agent_jobs(agent.tenant_id)

    job = (NetworkAgentJob.query
           .filter_by(tenant_id=agent.tenant_id, status='pending')
           .order_by(NetworkAgentJob.created_at)
           .with_for_update(skip_locked=True)
           .first())
    if not job:
        db.session.commit()  # still persist the heartbeat
        return '', 204

    device = db.session.get(NetworkDevice, job.device_id)
    if not device or device.tenant_id != agent.tenant_id:
        # The device vanished under the job. Fail it rather than hand out a
        # job the agent can't act on.
        job.status = 'failed'
        job.error = 'Device no longer exists'
        job.finished_at = datetime.utcnow()
        _complete_write_audit(job)
        db.session.commit()
        return '', 204

    job.status = 'claimed'
    job.claimed_at = datetime.utcnow()
    db.session.commit()
    return jsonify({
        'job_id': job.id,
        'device_id': device.id,
        'operation': job.operation,
        # Sent so the agent can VERIFY these against its own config, not so it
        # can trust them -- see the agent's host allowlist.
        'host': device.host,
        'api_port': device.api_port,
        'params': job.params or {},
    }), 200


# Real OLT labels captured off actual devices are short, customer-name-
# derived strings ("MoussaGhadir", "hezb_arabi_office") -- a few hundred
# characters is far above anything legitimate. Bounding it here matters
# because _propose_label_matches runs difflib.SequenceMatcher(onu_key,
# customer_key) once per unlinked customer on every GET
# .../label-matches?job_id= poll of this job (SequenceMatcher is roughly
# O(len(a)*len(b))), and production runs a single synchronous gunicorn
# worker. A megabyte-scale description would block the entire app for the
# duration of each such request, permanently, since the job is terminal
# and this never self-heals -- the same "one payload wedges one job
# forever" shape fix round 3 closed for crashes, here as a CPU/timeout
# wedge instead.
_MAX_OLT_DESCRIPTION_LENGTH = 500


def _validate_agent_result(operation, result):
    """Check a posted result matches the shape its operation is contracted
    to return, before agent_post_result ever stores it.

    The on-prem agent is outside this application's trust boundary: it's a
    separate process, on hardware this app doesn't control, posting
    arbitrary JSON over HTTPS. Three separate review rounds have found the
    same bug in this area -- job.result gets stored with no shape check, a
    downstream consumer (the tree view, the interface-label merge, the ONU
    label matcher) subscripts it, and raises. Because a job is terminal
    once this endpoint marks it 'done', that single malformed payload turns
    every future poll of that job into a 500, forever, with nothing to
    self-heal it. Rejecting the bad shape here, before it's ever stored,
    means a broken agent build shows up as a 400 in its own logs instead of
    permanently wedging some customer's tree view.

    Returns None when `result` matches the contract for `operation`, or a
    short string describing what's wrong (never raises). Only the three
    operations whose results this codebase actually parses into fields
    (olt_status's ONU list, device_health's optional interface list,
    cpe_locations's CPE-MAC-to-ONU map) have a contract worth enforcing here.
    test_connection's result is consumed as an opaque success message, so
    there's nothing to validate there -- but secret_status's result IS read
    (the frontend compares it against 'enabled'/'disabled' to color a chip)
    and so is active_session's (read for truthiness: "Currently connected"
    vs. "Not connected"). Neither read can raise on an unexpected shape, so
    there is still no shape worth enforcing here; this just corrects the
    previous claim that nothing reads them.
    """
    if operation == 'olt_status':
        if not isinstance(result, list):
            return 'result must be a list of ONU objects'
        for entry in result:
            if not isinstance(entry, dict):
                return 'every ONU entry must be an object'
            mac = entry.get('mac_address')
            if not isinstance(mac, str) or not mac:
                return 'every ONU entry must have a non-empty string mac_address'
            # Fix round 3: description is read by _propose_label_matches (via
            # _normalize_label) even though _resolve_onu_customers never
            # touches it. A truthy non-string (e.g. a purely numeric OLT
            # label parsed as an int) used to raise AttributeError there,
            # permanently wedging GET .../label-matches?job_id= for this job
            # -- the same failure class as mac_address above, one field to
            # the left. null is a legitimate "unlabelled ONU" value and must
            # stay accepted.
            description = entry.get('description')
            if description is not None and not isinstance(description, str):
                return 'every ONU entry description must be a string or null'
            # Fix round 4: an unbounded description is still a str, so it
            # passed the check above and reached SequenceMatcher on every
            # label-matches poll -- see _MAX_OLT_DESCRIPTION_LENGTH.
            if description is not None and len(description) > _MAX_OLT_DESCRIPTION_LENGTH:
                return 'every ONU entry description must be at most {} characters'.format(
                    _MAX_OLT_DESCRIPTION_LENGTH)
            # dereg_reason is optional (older connectors never send it) and
            # read by _onu_mass_drop_changes as a dict key. A string outside
            # ONU_DEREG_REASONS -- a code a newer connector learned -- is
            # stored and simply counted as unknown, so it is not rejected.
            reason = entry.get('dereg_reason')
            if reason is not None and (not isinstance(reason, str) or len(reason) > 32):
                return 'every ONU entry dereg_reason must be a short string or null'
        return None
    if operation == 'device_health':
        if not isinstance(result, dict):
            return 'result must be an object'
        interfaces = result.get('interfaces')
        if interfaces is not None:
            if (not isinstance(interfaces, list)
                    or not all(isinstance(i, dict) for i in interfaces)):
                return 'interfaces must be a list of objects'
            # Fix round 3: _with_interface_labels uses iface['name'] as a
            # dict key to look up its staff-assigned label. An unhashable
            # name (e.g. a list) raises TypeError: unhashable type there,
            # permanently wedging GET /api/network-jobs/<id> for this job.
            # null is legitimate (an interface the connector didn't name)
            # and must stay accepted.
            for iface in interfaces:
                name = iface.get('name')
                if name is not None and not isinstance(name, str):
                    return 'every interface name must be a string or null'
        return None
    if operation == 'cpe_locations':
        if not isinstance(result, dict):
            return 'result must be an object mapping CPE MAC to its ONU'
        for mac, entry in result.items():
            if not isinstance(entry, dict):
                return 'every CPE entry must be an object'
            onu_mac = entry.get('onu_mac')
            if not isinstance(onu_mac, str) or not onu_mac:
                return 'every CPE entry must have a non-empty string onu_mac'
    return None


# --- Network offline / back-online alerts ------------------------------------
# See docs/superpowers/specs/2026-10-14-network-offline-alerts-design.md.
# Three sources, one channel: web push on the 'network' topic to the tenant's
# admins and employees (the role that handles tickets/outages), each one
# also recorded as a NetworkAlertEvent.

NETWORK_ALERT_ROLES = ['admin', 'employee']
NETWORK_ALERT_KINDS = ('device_down', 'device_up', 'agent_offline', 'agent_online',
                       'onu_mass_drop', 'onu_recovered')
NETWORK_ALERT_EVENT_RETENTION_DAYS = 90
# A device must still be failing this long after its first failure before
# staff are told. Time-based rather than a count of failures because one
# scheduled tick posts two OLT results (olt_status + cpe_locations), so "two
# failures" could be a single timed-out walk.
DEVICE_DOWN_CONFIRM_SECONDS = 10 * 60
# The agent polls every few seconds, so a gap this long is not a blip. Much
# longer than AGENT_ONLINE_WINDOW_SECONDS on purpose: that one decides whether
# to queue a job right now, this one decides whether to wake someone up.
AGENT_OFFLINE_ALERT_SECONDS = 5 * 60
# A PON port's drop is "mass" when at least this many previously-online ONUs
# went offline between two walks AND they are at least this share of the
# port's previously-online ONUs -- one customer unplugging is not an outage.
ONU_MASS_DROP_MIN_COUNT = 3
ONU_MASS_DROP_MIN_FRACTION = 0.5
# An active port alert clears (with one "recovered" push) once this share of
# the dropped ONUs is back online.
ONU_RECOVERY_FRACTION = 0.5


def _raise_network_alert(tenant_id, kind, title, body, device_id=None, push=True):
    """Record one alert and push it. A push failure is logged, never raised:
    alerts are evaluated inside the agent's result POST and the scheduled job,
    and neither may fail because a push service is having a bad day."""
    db.session.add(NetworkAlertEvent(
        tenant_id=tenant_id, device_id=device_id, kind=kind,
        message='{}: {}'.format(title, body)[:500], pushed=push))
    if not push:
        return
    try:
        send_push_notification(
            {'title': title, 'body': body, 'tag': 'network-{}-{}'.format(kind, device_id or 'agent'),
             'url': '/?view=network-tree'},
            tenant_id=tenant_id, roles=NETWORK_ALERT_ROLES, topic='network')
    except Exception as e:
        logging.error(f"Network alert push failed for tenant {tenant_id} ({kind}): {e}")


def _agent_flagged_offline(tenant_id):
    agent = NetworkAgent.query.filter_by(tenant_id=tenant_id).first()
    return bool(agent and agent.offline_alerted_at)


def _evaluate_device_alert(device, status, now):
    """Turn a just-stamped device status into at most one push per outage.

    While the tenant's agent is flagged offline the site alert already covers
    this, so nothing is pushed AND alert_status is left alone -- the device
    alert can still fire once the agent is back and the device is still down.
    Not committed here; the caller's commit carries it."""
    if status == 'online':
        device.failing_since = None
        if device.alert_status == 'down':
            _raise_network_alert(
                device.tenant_id, 'device_up', '{} is back online'.format(device.name),
                '{} is reachable again.'.format(device.name), device_id=device.id)
        device.alert_status = 'online'
        return
    if device.failing_since is None:
        device.failing_since = now
    if device.alert_status == 'down':
        return
    if (now - device.failing_since).total_seconds() < DEVICE_DOWN_CONFIRM_SECONDS:
        return
    if _agent_flagged_offline(device.tenant_id):
        return
    if status == 'auth_failed':
        body = ('The agent reached {} but could not log in to it (credentials rejected) '
                'since {} UTC.').format(device.name, device.failing_since.strftime('%H:%M'))
    else:
        body = ('{} has not answered since {} UTC. Check its power and the link to it.'
                ).format(device.name, device.failing_since.strftime('%H:%M'))
    _raise_network_alert(device.tenant_id, 'device_down', '{} is offline'.format(device.name),
                         body, device_id=device.id)
    device.alert_status = 'down'


def _check_agent_heartbeat_alert(tenant_id, now=None):
    """Push once when the agent stops polling, once when it is back. An agent
    that never connected is not 'offline', it is not set up yet. A full power
    cut at the office takes the agent down with the CCR and OLT, so this is
    also the site-power alert. Commits."""
    agent = NetworkAgent.query.filter_by(tenant_id=tenant_id).first()
    if not agent or not agent.last_seen_at:
        return
    now = now or datetime.utcnow()
    silent_for = (now - agent.last_seen_at).total_seconds()
    if silent_for > AGENT_OFFLINE_ALERT_SECONDS and not agent.offline_alerted_at:
        _raise_network_alert(
            tenant_id, 'agent_offline', 'Network agent offline',
            ('The on-prem agent "{}" has not checked in since {} UTC. Either the agent PC is off, '
             'or the office lost power or internet. Devices cannot be monitored until it is back.'
             ).format(agent.name, agent.last_seen_at.strftime('%Y-%m-%d %H:%M')))
        agent.offline_alerted_at = now
        db.session.commit()
    elif silent_for <= AGENT_OFFLINE_ALERT_SECONDS and agent.offline_alerted_at:
        down_min = int((now - agent.offline_alerted_at).total_seconds() // 60)
        _raise_network_alert(
            tenant_id, 'agent_online', 'Network agent back online',
            'The on-prem agent "{}" is checking in again (alerted {} min ago).'.format(agent.name, down_min))
        agent.offline_alerted_at = None
        db.session.commit()


# vsol_olt's dereg_reason values. Anything else (None, N/A, a code a newer
# connector learned) counts as unknown.
ONU_DEREG_REASONS = ('power_off', 'wire_down')
# A PON-port drop is only labelled by cause when more than this share of the
# dropped ONUs agree. Unknown reasons count against it, so a drop the OLT
# could not explain is never labelled from a minority that it could.
ONU_DROP_CAUSE_MIN_FRACTION = 0.5


def _onu_mass_drop_changes(prev_rows, cur_rows, active_state):
    """Diff two olt_status ONU lists per PON port. Pure: returns
    (drops, recoveries, new_state) where new_state is the active-alert map to
    store back on the device ({pon_port: {'macs': [...], 'at': iso}}).

    Each drop carries 'reasons': {reason: count} over the dropped ONUs, from
    the current walk's dereg_reason, with None for an ONU the OLT gave no
    usable reason for (including one missing from the walk entirely).

    An ONU in prev that is missing from cur counts as dropped (the OLT can stop
    listing a deregistered ONU). A port with an active alert never alerts
    again until it recovers."""
    def online_by_port(rows):
        ports = {}
        for row in rows or []:
            if isinstance(row, dict) and row.get('status') == 'online' and row.get('mac_address'):
                ports.setdefault(row.get('pon_port') or '?', set()).add(row['mac_address'])
        return ports

    prev_online = online_by_port(prev_rows)
    cur_reason = {}
    for row in cur_rows or []:
        if isinstance(row, dict) and row.get('mac_address'):
            reason = row.get('dereg_reason')
            cur_reason[row['mac_address']] = reason if reason in ONU_DEREG_REASONS else None
    cur_online_all = set()
    for macs in online_by_port(cur_rows).values():
        cur_online_all |= macs

    state = dict(active_state or {})
    drops, recoveries = [], []
    for port, entry in sorted(state.items()):
        macs = set(entry.get('macs') or [])
        back = len(macs & cur_online_all)
        if macs and back / len(macs) >= ONU_RECOVERY_FRACTION:
            recoveries.append({'pon_port': port, 'back': back, 'dropped': len(macs)})
            del state[port]
    for port, macs in sorted(prev_online.items()):
        if port in state:
            continue
        dropped = macs - cur_online_all
        if (len(dropped) >= ONU_MASS_DROP_MIN_COUNT
                and len(dropped) / len(macs) >= ONU_MASS_DROP_MIN_FRACTION):
            reasons = {}
            for mac in dropped:
                reason = cur_reason.get(mac)
                reasons[reason] = reasons.get(reason, 0) + 1
            drops.append({'pon_port': port, 'dropped': len(dropped), 'was_online': len(macs),
                          'reasons': reasons})
            state[port] = {'macs': sorted(dropped), 'at': datetime.utcnow().isoformat()}
    return drops, recoveries, state


def _onu_mass_drop_body(drop):
    """The alert text for one _onu_mass_drop_changes drop. Names the cause
    only when most dropped ONUs agree on it (ONU_DROP_CAUSE_MIN_FRACTION):
    dying gasps mean the ONUs lost mains, i.e. an area power cut nobody
    needs to be dispatched for; LOS without a dying gasp means the light
    vanished, i.e. a fibre or splitter fault on that branch."""
    dropped, port = drop['dropped'], drop['pon_port']
    reasons = drop.get('reasons') or {}
    head = '{} of {} online ONUs on {} went offline at once'.format(
        dropped, drop['was_online'], port)
    power = reasons.get('power_off', 0)
    fibre = reasons.get('wire_down', 0)
    if dropped and power / dropped > ONU_DROP_CAUSE_MIN_FRACTION:
        return ('{} -- mostly powered off ({} of {} sent a dying gasp): '
                'probable area power outage.').format(head, power, dropped)
    if dropped and fibre / dropped > ONU_DROP_CAUSE_MIN_FRACTION:
        return ('{} -- mostly fibre LOS ({} of {} lost light without a dying gasp): '
                'probable fibre/splitter cut on that branch.').format(head, fibre, dropped)
    detail = ''
    if power or fibre:
        detail = ' ({} powered off, {} fibre LOS, {} unknown)'.format(
            power, fibre, dropped - power - fibre)
    return ('{}{} -- probable fibre/splitter cut or an area power outage on that branch.'
            ).format(head, detail)


def _evaluate_onu_alerts(job):
    """After an olt_status result is stored: compare it with the previous
    successful walk of the same OLT and push one alert per PON port that lost
    many ONUs at once. Individual ONUs going offline are left to the Network
    Tree. The message names the likely cause from the ONUs' dereg_reason --
    see _onu_mass_drop_body. Commits."""
    if job.operation != 'olt_status' or job.error or not isinstance(job.result, list):
        return
    device = NetworkDevice.query.filter_by(id=job.device_id, tenant_id=job.tenant_id).first()
    if device is None:
        return
    previous = NetworkAgentJob.query.filter(
        NetworkAgentJob.tenant_id == job.tenant_id,
        NetworkAgentJob.device_id == job.device_id,
        NetworkAgentJob.operation == 'olt_status',
        NetworkAgentJob.status == 'done',
        NetworkAgentJob.error.is_(None),
        NetworkAgentJob.id < job.id,
    ).order_by(NetworkAgentJob.id.desc()).first()
    if previous is None or not isinstance(previous.result, list):
        return
    drops, recoveries, state = _onu_mass_drop_changes(
        previous.result, job.result, device.onu_alert_state)
    for d in drops:
        _raise_network_alert(
            device.tenant_id, 'onu_mass_drop',
            '{}: {} ONUs dropped on {}'.format(device.name, d['dropped'], d['pon_port']),
            _onu_mass_drop_body(d),
            device_id=device.id)
    for r in recoveries:
        _raise_network_alert(
            device.tenant_id, 'onu_recovered',
            '{}: {} recovering'.format(device.name, r['pon_port']),
            '{} of the {} ONUs that dropped on {} are back online.'.format(
                r['back'], r['dropped'], r['pon_port']),
            device_id=device.id)
    if drops or recoveries:
        device.onu_alert_state = state
        db.session.commit()


def _prune_network_alert_events(tenant_id):
    cutoff = datetime.utcnow() - timedelta(days=NETWORK_ALERT_EVENT_RETENTION_DAYS)
    NetworkAlertEvent.query.filter(
        NetworkAlertEvent.tenant_id == tenant_id,
        NetworkAlertEvent.created_at < cutoff,
    ).delete(synchronize_session=False)


# The three classifications mikrotik.py/vsol_olt.py's _mark_checked ever sets
# (see NetworkDevice.last_status's comment) -- the only values this endpoint
# will ever use to stamp a device. Read back by the agent's execute_job and
# posted alongside the result as an optional 'status' field; see that
# function's docstring for when it's None.
_AGENT_DEVICE_STATUSES = ('online', 'unreachable', 'auth_failed')


def _stamp_device_status_from_agent(job, status, now=None):
    """In direct mode, the connector mutates the live NetworkDevice in-process
    and the caller's commit persists it -- see _run_device_operation_direct.
    The on-prem agent has no such side channel: it runs in a different
    process on hardware the cloud doesn't touch, so without this the status
    chip and "Last Check" column would read 'never checked' forever in the
    only mode this feature exists for, even right after a successful check.

    A status outside _AGENT_DEVICE_STATUSES -- absent because the operation
    doesn't classify a device (secret_status/active_session), or garbage from
    a buggy agent build -- is silently ignored rather than rejected: the
    result the agent just walked is still worth storing even if this one
    extra field is unusable, and the job's own outcome already communicates
    success/failure independently of this device-level classification.

    The device lookup is filtered by the job's own tenant_id rather than
    just its primary key. Today every job-creation path resolves its device
    through tenant_query(NetworkDevice), so job.device_id always already
    belongs to job.tenant_id -- but that is an invariant enforced three call
    sites away, not here, and this filter makes it impossible for a future
    job-creation path that skips tenant_query to make this function stamp
    status onto a device belonging to a different tenant.
    """
    if status not in _AGENT_DEVICE_STATUSES:
        return
    device = NetworkDevice.query.filter_by(
        id=job.device_id, tenant_id=job.tenant_id).first()
    if device is None:
        return  # the device vanished under the job, or tenant mismatch; nothing to stamp
    now = now or datetime.utcnow()
    device.last_status = status
    device.last_checked_at = now
    _evaluate_device_alert(device, status, now)


@app.route('/api/agent/jobs/<int:job_id>/result', methods=['POST'])
@limiter.limit("120 per minute")
@agent_token_required()
def agent_post_result(job_id):
    if not modules.is_enabled(db.session.get(Tenant, g.network_agent.tenant_id), 'network'):
        return modules.disabled_response('network')
    agent = g.network_agent
    agent.last_seen_at = datetime.utcnow()
    job = NetworkAgentJob.query.filter_by(
        id=job_id, tenant_id=agent.tenant_id).first()
    if not job:
        db.session.commit()
        return jsonify({'message': 'Job not found'}), 404
    if job.status != 'claimed':
        # silent=True: this is a best-effort read for the audit note below,
        # not the endpoint's real body parse (that happens only on the
        # 'claimed' path below) -- a malformed body here must still return
        # the 409 this branch exists to give, not a 400 from a strict parse.
        _note_late_agent_report(job, request.get_json(silent=True))
        db.session.commit()
        return jsonify({'error': 'Job is {}, not claimed'.format(job.status)}), 409

    data = request.json
    job.status = 'done'
    job.finished_at = datetime.utcnow()
    if data is not None and not isinstance(data, dict):
        # Fix round 3: valid JSON that isn't an object (e.g. a bare list)
        # made data.get('ok') below raise AttributeError -> 500, instead of
        # the 400 this boundary is supposed to return for any malformed
        # agent payload. Mirrors the malformed-result branch immediately
        # below: job goes terminal with no stored result and a descriptive
        # error, agent gets a 400 so a broken build surfaces in its own logs.
        #
        # Fix round 4: this check used to run against `request.json or {}`,
        # so a *falsy* non-object body ([], 0, false, "") was coerced to {}
        # before the isinstance check ever saw it, and fell through to a
        # silent 200 "agent reported a failure" instead of the 400 every
        # other malformed shape gets. Checking the raw value first, and only
        # defaulting a genuinely absent body (None) to {} afterwards, closes
        # that gap without changing behavior for a missing body.
        job.result = None
        job.error = 'Malformed request body from agent: expected a JSON object'
        _complete_write_audit(job)
        db.session.commit()
        return jsonify({'error': job.error}), 400
    data = data or {}
    _stamp_device_status_from_agent(job, data.get('status'))
    if data.get('ok'):
        result = data.get('result')
        problem = _validate_agent_result(job.operation, result)
        if problem:
            # Do not store the malformed payload. Mark the job terminal with
            # a clear error so the browser's poll ends cleanly (see
            # get_network_job) instead of hanging until the claimed-job
            # timeout, and 400 the agent so a broken build surfaces in its
            # own logs rather than failing silently.
            job.result = None
            job.error = 'Malformed {} result from agent: {}'.format(job.operation, problem)
            # A no-op today -- _validate_agent_result has no contract for
            # suspend_secret/unsuspend_secret, so `problem` is always None for
            # them and this branch is unreachable for a write. Called anyway
            # because _complete_write_audit documents itself as required on
            # EVERY terminal transition, and this is one: the day someone adds
            # a validation contract for a write, the alternative is that the
            # audit row silently stays 'queued' for a disconnect that happened.
            _complete_write_audit(job)
            db.session.commit()
            return jsonify({'error': job.error}), 400
        job.result = result
        job.error = None
    else:
        job.result = None
        job.error = data.get('error') or 'The agent reported a failure'
    # Close out the audit row for a relayed write. The job row itself will be
    # pruned; this is the record that lasts. (Also called from every OTHER
    # terminal transition a write job can take -- see _complete_write_audit's
    # docstring; this is only the happy-path call site.)
    _complete_write_audit(job)
    db.session.commit()
    if job.operation == 'olt_status' and not job.error:
        # Like the auto-apply below: an alerting failure must never turn into
        # a failure response to the agent.
        try:
            _evaluate_onu_alerts(job)
        except Exception as e:
            db.session.rollback()
            logging.error(f"ONU alert evaluation for job {job.id} failed: {e}")
    if job.operation == 'cpe_locations' and not job.error and (job.params or {}).get('_scheduled'):
        # Scheduler-created jobs (see _create_scheduled_device_job) have no
        # human waiting to click a separate "apply" button -- auto-apply
        # here, in the agent's own result-POST request. A human-triggered
        # cpe_locations job (no _scheduled marker) is unaffected: it still
        # requires the separate, JWT-gated apply_customer_locations call the
        # frontend already makes. Any failure here must not turn into a
        # failure response to the agent -- the job itself already completed
        # successfully; only the auto-apply step's own outcome is at risk.
        try:
            _apply_cpe_locations(job.result, tenant_id=job.tenant_id)
        except Exception as e:
            db.session.rollback()
            logging.error(f"Auto-apply of scheduled cpe_locations job {job.id} failed: {e}")
    return jsonify({'message': 'Recorded'}), 200


# A pending job nobody claimed within this window is expired; a claimed job
# with no result within this one is failed (the agent probably died mid-walk).
JOB_CLAIM_TIMEOUT_SECONDS = 30
JOB_RESULT_TIMEOUT_SECONDS = 120

# NetworkAgentJob has no retention and (by design, see _expire_job_if_stale's
# docstring) no scheduled job to add one -- there wasn't a reliable one to
# piggyback on when this was written (see NetworkAgentJob's own docstring).
# A real Cron Job could prune this on its own schedule now, but this reuses
# the lazy pattern already established for expiry above instead of adding
# one, since nothing has needed it enough to be worth the change. Every
# check-now, OLT refresh, and label-matcher open writes a permanent row, and
# an olt_status result stores the OLT's full ONU list (~75 ONUs, roughly
# 15-20 KB of JSON each) -- this applies to direct-mode tenants too, which
# previously wrote nothing at all for a check. Production is Supabase free
# tier, capped at 500 MB total across every tenant's data.
#
# So instead: prune opportunistically on the same path
# that grows the table, right before the write that already commits (see
# _create_device_job). 7 days is long enough that a tenant investigating an
# issue from a few days back still finds the terminal job that recorded it,
# but short enough that even a tenant polling label-matches or clicking
# check-now repeatedly never accumulates more than a week's worth of terminal
# rows -- keeping this table's growth bounded independent of how often any
# one tenant triggers a check.
NETWORK_AGENT_JOB_RETENTION_DAYS = 7


def _mark_job_if_stale(job, now):
    """Move one timed-out job to its terminal state, without committing.
    True if the job changed. Shared by the per-job read path below and the
    per-tenant sweep, so both reach the same verdict with the same message."""
    if job.status == 'pending' and job.created_at:
        if (now - job.created_at).total_seconds() > JOB_CLAIM_TIMEOUT_SECONDS:
            job.status = 'expired'
            job.error = 'The agent did not pick this up. Is it still running?'
            job.finished_at = now
            _complete_write_audit(job)
            return True
    elif job.status == 'claimed' and job.claimed_at:
        if (now - job.claimed_at).total_seconds() > JOB_RESULT_TIMEOUT_SECONDS:
            job.status = 'failed'
            job.error = 'The agent claimed this check but never reported back.'
            job.finished_at = now
            _complete_write_audit(job)
            return True
    return False


def _expire_job_if_stale(job):
    """Lazy expiry, evaluated when a job is read. Not a scheduled task -- a
    Cron Job could do this now, but the request paths below already cover it.

    A job nobody ever reads -- the automatic unsuspend from
    _maybe_restore_mikrotik_access, or a tab closed mid-check -- is closed by
    _sweep_stale_agent_jobs instead, which hangs the same verdict on two
    requests that always happen: the agent's poll and the next job creation.
    """
    if _mark_job_if_stale(job, datetime.utcnow()):
        db.session.commit()
    return job


def _sweep_stale_agent_jobs(tenant_id):
    """Close this tenant's timed-out 'pending'/'claimed' jobs, without
    committing -- the caller's own commit persists the sweep.

    Called from agent_poll_job BEFORE it picks a job, so a pending job left
    over from an agent outage expires instead of being performed hours after
    the cloud stopped expecting it (the claim query has no age check of its
    own), and a job the agent claimed and then died on is failed on its first
    poll after restart. Also called from job creation, which still runs when
    the agent never comes back. Either way the paired NetworkWriteAudit row
    leaves 'queued' via _complete_write_audit.

    If the agent is gone for good and nothing creates another job, stale rows
    stay put -- but nothing will ever claim them either, so they are inert.
    """
    now = datetime.utcnow()
    claim_cutoff = now - timedelta(seconds=JOB_CLAIM_TIMEOUT_SECONDS)
    result_cutoff = now - timedelta(seconds=JOB_RESULT_TIMEOUT_SECONDS)
    stale = NetworkAgentJob.query.filter(
        NetworkAgentJob.tenant_id == tenant_id,
        db.or_(
            db.and_(NetworkAgentJob.status == 'pending',
                    NetworkAgentJob.created_at < claim_cutoff),
            db.and_(NetworkAgentJob.status == 'claimed',
                    NetworkAgentJob.claimed_at < result_cutoff),
        ),
    ).all()
    for job in stale:
        _mark_job_if_stale(job, now)


def _run_device_operation_direct(device, operation, params):
    """Run a connector in this process. Only reached in 'direct' mode, which is
    how local development and every non-agent tenant work."""
    params = params or {}
    if operation == 'olt_status':
        return _get_olt_status_core(
            device, block=True, timeout=_OLT_CHECK_ACQUIRE_TIMEOUT_SECONDS)
    if operation == 'cpe_locations':
        return _get_cpe_locations_core(
            device, block=True, timeout=_OLT_CHECK_ACQUIRE_TIMEOUT_SECONDS)
    if operation == 'device_health':
        return mikrotik.get_device_health(device)
    if operation == 'test_connection':
        return mikrotik.test_connection(device)
    if operation == 'secret_status':
        return mikrotik.get_secret_status(device, params.get('pppoe_username'))
    if operation == 'active_session':
        return mikrotik.get_active_session(device, params.get('pppoe_username'))
    return False, 'Unsupported operation: {}'.format(operation)


def _tenant_access_mode():
    settings = tenant_query(BusinessSettings).first()
    return (settings.network_access_mode if settings else None) or 'direct'


def _prune_stale_agent_jobs(tenant_id):
    """Delete this tenant's own terminal jobs older than the retention
    window. Terminal only ('done'/'failed'/'expired') -- a 'pending' or
    'claimed' job is still live work in flight and must never be deleted out
    from under a poll. Scoped to this one tenant (not a global sweep) since
    it's called from a per-tenant request path; every tenant gets pruned the
    next time any of them creates a job. See NETWORK_AGENT_JOB_RETENTION_DAYS
    for why this exists instead of a scheduled cleanup."""
    cutoff = datetime.utcnow() - timedelta(days=NETWORK_AGENT_JOB_RETENTION_DAYS)
    NetworkAgentJob.query.filter(
        NetworkAgentJob.tenant_id == tenant_id,
        NetworkAgentJob.status.in_(('done', 'failed', 'expired')),
        NetworkAgentJob.created_at < cutoff,
    ).delete(synchronize_session=False)


def _prune_scheduled_agent_jobs(tenant_id):
    """Scheduler-created jobs (see _create_scheduled_device_job) have no
    human audit value -- nobody ever opens one -- and accumulate at a much
    higher rate than human-triggered jobs (every 15 minutes, forever, vs.
    on-demand). Pruned on a much shorter window than
    NETWORK_AGENT_JOB_RETENTION_DAYS to protect the 500 MB production
    storage cap (see that constant's own docstring) from an unbounded 24/7
    producer. requested_by_user_id IS NULL is used as the "system-created"
    signal rather than querying the JSON params column, which SQLite and
    Postgres handle very differently for containment and isn't indexed here
    -- every job this feature creates has no requested_by_user_id, and no
    other code path creates an olt_status/cpe_locations/device_health job
    that way."""
    cutoff = datetime.utcnow() - timedelta(days=1)
    NetworkAgentJob.query.filter(
        NetworkAgentJob.tenant_id == tenant_id,
        NetworkAgentJob.requested_by_user_id.is_(None),
        NetworkAgentJob.operation.in_(NETWORK_FRESHNESS_OPERATIONS),
        NetworkAgentJob.status.in_(('done', 'failed', 'expired')),
        NetworkAgentJob.created_at < cutoff,
    ).delete(synchronize_session=False)


def find_outstanding_job(tenant_id, device_id, operation, params_match=None):
    """Find live work without loading result payloads; params matching is portable.

    Lock the device until the caller commits its reuse/insert decision on
    PostgreSQL. SQLite needs a no-op update to acquire its writer lock
    before the lookup, since it ignores FOR UPDATE.
    Stale transitions are flushed with the caller's transaction.
    """
    from sqlalchemy.orm import defer

    if db.session.get_bind().dialect.name == 'sqlite':
        NetworkDevice.query.filter_by(tenant_id=tenant_id, id=device_id).update(
            {NetworkDevice.id: NetworkDevice.id}, synchronize_session=False)
    else:
        NetworkDevice.query.filter_by(tenant_id=tenant_id, id=device_id).with_for_update().first()
    candidates = NetworkAgentJob.query.options(defer(NetworkAgentJob.result)).filter(
        NetworkAgentJob.tenant_id == tenant_id,
        NetworkAgentJob.device_id == device_id,
        NetworkAgentJob.operation == operation,
        NetworkAgentJob.status.in_(('pending', 'claimed')),
    ).order_by(NetworkAgentJob.id).all()
    for job in candidates:
        if params_match is not None and not params_match(job.params or {}):
            continue
        if _mark_job_if_stale(job, datetime.utcnow()):
            db.session.flush()
            continue
        return job
    return None


def _create_device_job(device, operation, params=None, commit=True):
    """Create a job for this device operation.

    Returns (job, None) on success or (None, message) when the work cannot be
    accepted. In 'direct' mode the connector runs inline and the returned job
    is already terminal, so callers -- and the frontend -- have one shape.

    commit=False defers durability to a flush: the job is INSERTed (job.id is
    populated -- both Postgres and SQLite assign the primary key on INSERT,
    before COMMIT) but the transaction is left open for the caller to commit.
    This exists for _perform_customer_write and _maybe_restore_mikrotik_access,
    the two agent-mode write callers that pair this job with a
    NetworkWriteAudit row via _record_write_audit: with the default commit=True
    the job becomes durable -- and claimable, and actionable -- here, before
    that audit row even exists, so a failure between this return and the
    caller's own commit would strand a queued, actionable write with no audit
    row at all. Passing commit=False and committing once in the caller, after
    both the job and the audit are in the session, is what makes them land
    together or not at all for real. See _record_write_audit's docstring.
    """
    if operation not in AGENT_OPERATIONS:
        return None, 'Unsupported operation: {}'.format(operation)

    permitted = DEVICE_TYPE_OPERATIONS.get(device.device_type, ())
    if operation not in permitted:
        return None, 'A {} device cannot perform {}.'.format(
            device.device_type, operation)

    if (_tenant_access_mode() == 'agent'
            and operation in ('olt_status', 'cpe_locations', 'device_health')):
        outstanding = find_outstanding_job(
            device.tenant_id, device.id, operation,
            lambda p: not p.get('_scheduled'))
        if outstanding:
            if commit:
                db.session.commit()
            return outstanding, None

    # No current_user_obj() helper exists in this codebase; resolve the acting
    # user the same way every other endpoint does. This field is informational
    # only, so a lookup miss (e.g. no JWT in scope) must never block the job.
    current_username = get_jwt_identity()
    current_user = User.query.filter_by(username=current_username).first() if current_username else None

    job = NetworkAgentJob(
        tenant_id=device.tenant_id, device_id=device.id,
        operation=operation, params=params or {},
        requested_by_user_id=current_user.id if current_user else None,
    )

    if _tenant_access_mode() != 'agent':
        ok, value = _run_device_operation_direct(device, operation, params)
        job.status = 'done'
        job.finished_at = datetime.utcnow()
        job.result = value if ok else None
        job.error = None if ok else value
        _sweep_stale_agent_jobs(device.tenant_id)
        _prune_stale_agent_jobs(device.tenant_id)
        db.session.add(job)
        if commit:
            db.session.commit()
        else:
            db.session.flush()
        return job, None

    agent = tenant_query(NetworkAgent).first()
    if not agent or not agent.is_online():
        last = agent.last_seen_at.strftime('%Y-%m-%d %H:%M:%S') if (agent and agent.last_seen_at) else 'never'
        return None, 'Agent offline (last seen {}). Start the agent on your network and try again.'.format(last)

    _sweep_stale_agent_jobs(device.tenant_id)
    _prune_stale_agent_jobs(device.tenant_id)
    db.session.add(job)
    if commit:
        db.session.commit()
    else:
        db.session.flush()
    return job, None


def _create_scheduled_device_job(device, operation, *, run_tenant_maintenance=True):
    """Agent-mode-only sibling of _create_device_job for the periodic
    freshness scheduler (see docs/superpowers/specs/
    2026-09-17-network-tree-scheduled-freshness-design.md). Never called
    from a request -- there is no JWT to derive a tenant or current user
    from, so this uses device.tenant_id directly instead of
    _tenant_access_mode()/tenant_query(NetworkAgent), and always stamps
    requested_by_user_id=None with params={'_scheduled': True} so
    agent_post_result knows to auto-apply a completed cpe_locations job's
    result instead of waiting for a human's separate apply click.

    Returns (job, None) on success or (None, message) -- same shape as
    _create_device_job -- when the device can't perform this operation or
    its tenant's agent is offline. Only ever called for an agent-mode
    tenant's OLT (the scheduler already filters to that before calling
    this), so there is no 'direct' mode branch here at all.
    """
    if operation not in AGENT_OPERATIONS:
        return None, 'Unsupported operation: {}'.format(operation)
    permitted = DEVICE_TYPE_OPERATIONS.get(device.device_type, ())
    if operation not in permitted:
        return None, 'A {} device cannot perform {}.'.format(
            device.device_type, operation)

    agent = NetworkAgent.query.filter_by(tenant_id=device.tenant_id).first()
    if not agent or not agent.is_online():
        last = agent.last_seen_at.strftime('%Y-%m-%d %H:%M:%S') if (agent and agent.last_seen_at) else 'never'
        return None, 'Agent offline (last seen {}). Start the agent on your network and try again.'.format(last)

    job = NetworkAgentJob(
        tenant_id=device.tenant_id, device_id=device.id,
        operation=operation, params={'_scheduled': True},
        requested_by_user_id=None,
    )
    if run_tenant_maintenance:
        _sweep_stale_agent_jobs(device.tenant_id)
        _prune_stale_agent_jobs(device.tenant_id)
    db.session.add(job)
    db.session.commit()
    return job, None


def _record_write_audit(customer, device, action, outcome, message=None,
                        job_id=None, user_id=None, username=None):
    """Record one PPPoE write. Added to the session, not committed -- the
    caller's own commit carries it.

    In direct mode that commit is the only one this write ever makes, so the
    audit lands or the whole request rolls back together, trivially. In agent
    mode this is paired with a NetworkAgentJob the caller already created via
    _create_device_job(..., commit=False) -- deferred to a flush rather than a
    commit for exactly this reason (see that function's docstring) -- so the
    job and this audit row are still both merely pending in the same session
    when the caller's own commit finally runs, and they land together or not
    at all there too. Without commit=False -- i.e. _create_device_job
    committing the job on its own, the default everywhere else it's called --
    the job would already be durable, and the agent free to claim and act on
    it, before this function even runs; a failure between that commit and
    this one would leave the job queued with no audit at all -- the one
    outcome this table exists to prevent.

    pppoe_username is copied in rather than looked up later: the audit must say
    what was actually acted on even if the customer row is edited afterwards.

    user_id/username must both come from the same resolved User row (or both
    stay None for the automatic, nobody-clicked-it restore) -- username is the
    snapshot that keeps "a human did this and their account was later deleted"
    distinct from "no human was involved", once requested_by_user_id's own
    ondelete='SET NULL' has fired. See NetworkWriteAudit.requested_by_username.
    """
    db.session.add(NetworkWriteAudit(
        tenant_id=customer.tenant_id,
        customer_id=customer.id,
        network_device_id=device.id if device else None,
        pppoe_username=customer.pppoe_username or '',
        action=action,
        requested_by_user_id=user_id,
        requested_by_username=username,
        job_id=job_id,
        outcome=outcome,
        message=message,
    ))


def _with_interface_labels(job, payload):
    """Merge staff-assigned interface labels onto a device_health job's result,
    at read time rather than write time. Labels are cloud-side data staff can
    edit between the check running and the result being viewed, and the
    on-prem agent has no access to them at all -- reading them here always
    reflects the current labels, whether the job ran in-process or on an
    agent's box.

    Deliberately defensive: this runs on a polling endpoint hit repeatedly by
    the browser, so a missing 'interfaces' key, a since-deleted device row, or
    a malformed entry inside the list must fall through cleanly rather than
    raise. The last of those matters because agent-mode results are whatever
    JSON the on-prem agent posted (see agent_post_result), not something this
    endpoint can assume is well-formed -- a bad entry here must not turn every
    subsequent poll of that job into a 500.

    That includes an interface's 'name': it's used below as a dict key to
    look up that interface's label, and a 'name' that isn't hashable (e.g. a
    list, from a malformed agent payload) would raise TypeError: unhashable
    type right there. New results are rejected at the boundary by
    _validate_agent_result's interface-name check (fix round 3); this stays
    defensive for rows stored before that validation existed. Since `labels`
    is only ever keyed by string interface names, any non-string 'name'
    (hashable or not, missing or not) can never have a label to find anyway,
    so it degrades to the same label: None a missing name already gets.
    """
    if job.operation != 'device_health' or job.status != 'done':
        return payload
    result = payload.get('result')
    interfaces = result.get('interfaces') if isinstance(result, dict) else None
    if not isinstance(interfaces, list):
        return payload
    device = tenant_query(NetworkDevice).filter_by(id=job.device_id).first()
    labels = (device.interface_labels or {}) if device else {}
    payload = dict(payload)
    payload['result'] = dict(result)
    payload['result']['interfaces'] = [
        {**iface,
         'label': labels.get(iface.get('name')) if isinstance(iface.get('name'), str) else None}
        if isinstance(iface, dict) else iface
        for iface in interfaces
    ]
    return payload


@app.route('/api/network-jobs/<int:job_id>', methods=['GET'])
@jwt_required()
@network_view_required()
@require_module('network')
def get_network_job(job_id):
    job = tenant_query(NetworkAgentJob).filter_by(id=job_id).first()
    if not job:
        return jsonify({'message': 'Job not found'}), 404
    job = _expire_job_if_stale(job)
    payload = _with_interface_labels(job, job.to_dict())
    if job.operation == 'olt_status' and job.status == 'done' and job.result:
        # Resolved at read time, not at write time: the customer<->ONU links
        # can change between the walk and the render (the label matcher writes
        # them), and the agent has no access to Customer rows anyway.
        payload = dict(payload)
        payload['result'] = _resolve_onu_customers(job.result)
    return jsonify(payload), 200


@app.route('/api/network-agents', methods=['GET'])
@jwt_required()
@network_view_required()
@require_module('network')
def list_network_agents():
    agents = tenant_query(NetworkAgent).order_by(NetworkAgent.name).all()
    return jsonify([a.to_dict() for a in agents]), 200


@app.route('/api/network-agents', methods=['POST'])
@jwt_required()
@admin_required()
@require_module('network')
def create_network_agent():
    if tenant_query(NetworkAgent).first():
        return jsonify({'error': 'This tenant already has an agent. '
                                 'Regenerate its token instead.'}), 400
    data = request.json or {}
    try:
        agent = NetworkAgent(name=data.get('name') or 'Network Agent', token_hash='')
        db.session.add(agent)
        db.session.flush()          # assign the id -- the token embeds it
        token = _issue_agent_token(agent)
        db.session.commit()
        # The only time the token is ever returned. It is not recoverable.
        return jsonify({'agent': agent.to_dict(), 'token': token}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


@app.route('/api/network-agents/<int:agent_id>/regenerate-token', methods=['POST'])
@jwt_required()
@admin_required()
@require_module('network')
def regenerate_network_agent_token(agent_id):
    agent = tenant_query(NetworkAgent).filter_by(id=agent_id).first()
    if not agent:
        return jsonify({'message': 'Agent not found'}), 404
    try:
        token = _issue_agent_token(agent)
        db.session.commit()
        return jsonify({'agent': agent.to_dict(), 'token': token}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


@app.route('/api/network-tree', methods=['GET'])
@jwt_required()
@network_view_required()
@require_module('network')
def get_network_tree():
    """The device skeleton plus each device's last known result -- no device is
    contacted here. Live data is refreshed per-device, on demand, via the
    refresh endpoints; this is what lets the page render before any of that
    completes."""
    devices = tenant_query(NetworkDevice).order_by(NetworkDevice.name).all()
    return jsonify({'tree': _build_device_tree(
        devices, _latest_results_by_device(devices),
        _latest_locate_at_by_device(devices))}), 200


@app.route('/api/network-tree/olt/<int:device_id>/refresh', methods=['POST'])
@jwt_required()
@network_view_required()
@require_module('network')
def refresh_olt_onus(device_id):
    device = tenant_query(NetworkDevice).filter_by(id=device_id).first()
    if not device:
        return jsonify({'message': 'Network device not found!'}), 404
    if device.device_type != 'vsol_olt':
        return jsonify({'error': 'That device is not an OLT'}), 400
    job, error = _create_device_job(device, 'olt_status')
    if error:
        return jsonify({'ok': False, 'message': error, 'job_id': None,
                        'device': device.to_dict()}), 200
    return jsonify({'ok': True, 'message': None, 'job_id': job.id,
                    'device': device.to_dict()}), 200


# A match whose normalised label and name are exactly equal always proposes,
# at any length, with confidence 1.0 -- that is the common case: real OLT
# labels are mostly the customer's name with the spaces squeezed out
# ("MoussaGhadir") and arbitrary capitalisation ("aLIhACHEM"), both of which
# normalise to an exact match against "Moussa Ghadir" / "Ali Hachem".
#
# A non-exact match only proposes above this difflib.SequenceMatcher ratio,
# and only once both normalised strings are at least _LABEL_FUZZY_MIN_LENGTH
# characters long. difflib's ratio is NOT length-normalised, so short
# unrelated names cross 0.82 on tiny absolute differences -- "ali" vs "alia"
# and "sam" vs "sami" both score 0.857 -- which would falsely link two
# different customers. The length gate keeps the threshold meaningful for the
# genuine long near-misses (a missing initial, a doubled letter) it was tuned
# for, without pairing short, ordinarily-distinct names.
_LABEL_MATCH_THRESHOLD = 0.82
_LABEL_FUZZY_MIN_LENGTH = 6


def _normalize_label(text):
    """Strip everything that varies between an OLT label and a customer name:
    case, spaces, underscores, punctuation.

    A value that isn't a string -- e.g. a purely numeric OLT label like
    12345, parsed as an int rather than a string (the same failure mode
    _normalize_mac guards against for mac_address; see its docstring) --
    normalizes to '' rather than reaching str.lower(), so it never raises.
    An empty normalized label is already the "unlabelled ONU" case
    _propose_label_matches skips (`if not onu_key: continue`), so a
    non-string description degrades to exactly that instead of wedging
    every future GET .../label-matches?job_id= for that job. New results
    are rejected at the boundary by _validate_agent_result's description
    check (fix round 3); this stays defensive for rows stored before that
    validation existed.
    """
    return re.sub(r'[^a-z0-9]', '', text.lower()) if isinstance(text, str) else ''


def _propose_label_matches(onus, customers):
    """Pair labelled ONUs with unlinked customers, best matches first.

    Greedy on descending confidence, and each ONU and each customer is claimed
    at most once -- so two similar labels can't both grab the same customer.
    Returns (proposals, unmatched_onus, unmatched_customers).

    `onus` comes (transitively) from a job's stored result -- whatever JSON
    an on-prem agent posted. Results are now validated at the boundary (see
    agent_post_result / _validate_agent_result), but rows stored before that
    validation existed can still be malformed, so this stays defensive.
    Matching happens by MAC, so an entry that isn't a dict, has no
    'mac_address', or whose 'mac_address' isn't a string (e.g. a colon-less
    MAC parsed as an int) can't be matched to a customer by definition; it's
    dropped here rather than raising, before any of the matching logic below
    (which is unchanged) ever sees it -- in particular before the tie-break
    sort below ever has to compare a 'mac_address' value against another,
    which would raise if the two were of different types.
    """
    onus = [o for o in onus if isinstance(o, dict) and _normalize_mac(o.get('mac_address'))]
    candidates = []
    exact = {}
    normalized_customers = []
    for customer in customers:
        key = _normalize_label(customer.name)
        if key:
            exact.setdefault(key, []).append(customer)
            normalized_customers.append((customer, key))
    for onu in onus:
        onu_key = _normalize_label(onu.get('description'))
        if not onu_key:
            continue  # unlabelled ONU -- nothing to match on
        candidates.extend((1.0, onu, customer) for customer in exact.get(onu_key, ()))
        if len(onu_key) < _LABEL_FUZZY_MIN_LENGTH:
            continue
        # Keep the original a=ONU, b=customer orientation: ratio can be
        # asymmetric, and autojunk depends on b.
        matcher = difflib.SequenceMatcher(None, onu_key, '')
        for customer, customer_key in normalized_customers:
            if onu_key == customer_key or len(customer_key) < _LABEL_FUZZY_MIN_LENGTH:
                continue
            if 2 * min(len(onu_key), len(customer_key)) / (len(onu_key) + len(customer_key)) < _LABEL_MATCH_THRESHOLD:
                continue
            matcher.set_seq2(customer_key)
            if (matcher.real_quick_ratio() < _LABEL_MATCH_THRESHOLD
                    or matcher.quick_ratio() < _LABEL_MATCH_THRESHOLD):
                continue
            ratio = matcher.ratio()
            if ratio < _LABEL_MATCH_THRESHOLD:
                continue
            candidates.append((ratio, onu, customer))

    candidates.sort(key=lambda row: (-row[0], row[1]['mac_address'], row[2].id))
    claimed_macs, claimed_customers, proposals = set(), set(), []
    for ratio, onu, customer in candidates:
        if onu['mac_address'] in claimed_macs or customer.id in claimed_customers:
            continue
        claimed_macs.add(onu['mac_address'])
        claimed_customers.add(customer.id)
        proposals.append({
            'onu': onu,
            'customer': {'id': customer.id, 'name': customer.name},
            'confidence': round(ratio, 3),
        })

    unmatched_onus = [o for o in onus if o['mac_address'] not in claimed_macs]
    unmatched_customers = [
        {'id': c.id, 'name': c.name} for c in customers if c.id not in claimed_customers
    ]
    return proposals, unmatched_onus, unmatched_customers


@app.route('/api/network-tree/olt/<int:device_id>/label-matches', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def get_onu_label_matches(device_id):
    """Two-phase. Without job_id: start a walk and return the job. With
    job_id: compute proposals from that job's stored ONU list.

    Matching stays in the cloud because it needs Customer rows -- the agent
    only ever returns what the OLT reported.
    """
    device = tenant_query(NetworkDevice).filter_by(id=device_id).first()
    if not device:
        return jsonify({'message': 'Network device not found!'}), 404
    if device.device_type != 'vsol_olt':
        return jsonify({'error': 'That device is not an OLT'}), 400

    raw_job_id = request.args.get('job_id')
    if not raw_job_id:
        job, error = _create_device_job(device, 'olt_status')
        if error:
            return jsonify({'ok': False, 'message': error, 'job_id': None,
                            'proposals': [], 'unmatched_onus': [],
                            'unmatched_customers': []}), 200
        return jsonify({'ok': True, 'message': None, 'job_id': job.id,
                        'proposals': [], 'unmatched_onus': [],
                        'unmatched_customers': []}), 200

    try:
        job_id = int(raw_job_id)
    except (TypeError, ValueError):
        return jsonify({'message': 'Invalid job_id'}), 400

    job = tenant_query(NetworkAgentJob).filter_by(id=job_id).first()
    # The operation check doesn't just mirror device_id -- without it,
    # correctness would rest entirely on the convention (followed today by
    # all three _create_device_job call sites) that a device_health job is
    # never created for a vsol_olt device. Check it here instead of trusting
    # that convention to hold forever.
    if not job or job.device_id != device.id or job.operation != 'olt_status':
        return jsonify({'message': 'Job not found'}), 404
    _expire_job_if_stale(job)
    if job.status != 'done':
        return jsonify({'ok': False, 'message': job.error or 'Still running',
                        'job_id': job.id, 'status': job.status, 'proposals': [],
                        'unmatched_onus': [], 'unmatched_customers': []}), 200
    if job.error:
        return jsonify({'ok': False, 'message': job.error, 'job_id': job.id,
                        'status': job.status, 'proposals': [],
                        'unmatched_onus': [], 'unmatched_customers': []}), 200

    linked = {
        (c.onu_mac_address or '').strip().lower()
        for c in tenant_query(Customer).filter(Customer.onu_mac_address.isnot(None)).all()
    }
    # Only ever propose for work still to be done: ONUs nobody is linked to,
    # and customers with no ONU yet. Normalise the ONU side the same way the
    # customer side already is (via _normalize_mac, which also tolerates a
    # non-string mac_address), rather than trusting the connector to always
    # hand back lowercase string MACs. Results are validated at the boundary
    # now (see agent_post_result), but this stays defensive for rows stored
    # before that validation existed: a non-list job.result is treated as no
    # ONUs at all rather than iterated, and a non-dict entry is dropped
    # before .get() is called on it -- both would otherwise raise before
    # _propose_label_matches even gets a chance to skip the entry itself.
    onus = [o for o in (job.result if isinstance(job.result, list) else [])
            if isinstance(o, dict) and _normalize_mac(o.get('mac_address')) not in linked]
    customers = tenant_query(Customer).with_entities(Customer.id, Customer.name).filter(
        Customer.onu_mac_address.is_(None)).order_by(Customer.name).all()

    proposals, unmatched_onus, unmatched_customers = _propose_label_matches(onus, customers)
    return jsonify({'ok': True, 'message': None, 'job_id': job.id, 'status': 'done',
                    'proposals': proposals, 'unmatched_onus': unmatched_onus,
                    'unmatched_customers': unmatched_customers}), 200


@app.route('/api/network-tree/olt/<int:device_id>/label-matches/apply', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def apply_onu_label_matches(device_id):
    device = tenant_query(NetworkDevice).filter_by(id=device_id).first()
    if not device:
        return jsonify({'message': 'Network device not found!'}), 404
    if device.device_type != 'vsol_olt':
        return jsonify({'error': 'That device is not an OLT'}), 400
    links = (request.json or {}).get('links') or []

    # Validate every link before mutating anything. Returning a 400 partway
    # through a mutate-as-you-go loop risked an autoflush pushing earlier
    # in-memory mutations to the DB on the next SELECT even though we meant
    # to reject the whole batch -- resolve and check everything first, so a
    # bad entry anywhere in the list can never leave an earlier one applied.
    # Both the resolve pass and the mutate pass live under one try/except so
    # a malformed entry (not a dict, a non-string mac_address, etc.) still
    # gets caught and turned into a clean 400 instead of an unhandled 500 --
    # it just does so before any Customer attribute has been touched.
    try:
        resolved = []
        for link in links:
            mac, mac_error = _validate_mac_address(link.get('mac_address'), allow_empty=False)
            if mac_error:
                return jsonify({'error': mac_error}), 400
            customer = tenant_query(Customer).filter_by(id=link.get('customer_id')).first()
            if not customer:
                return jsonify({'error': 'customer_id {} is not in this tenant'.format(
                    link.get('customer_id'))}), 400
            resolved.append((customer, mac))

        for customer, mac in resolved:
            customer.onu_mac_address = mac
        db.session.commit()
        return jsonify({'applied': len(resolved)}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


def _apply_cpe_locations(result, tenant_id=None):
    """Write each located customer's remembered ONU. Returns counts.

    Deliberately never clears: a customer whose CPE was not in this result is
    left completely alone, placement and timestamp both. That is what makes
    this a memory rather than a live view -- a router switched off must not
    erase where we know its owner lives.

    Defensive about `result`'s shape for the same reason
    _resolve_onu_customers is: in agent mode this is whatever JSON the on-prem
    agent posted. _validate_agent_result rejects the worst shapes at the
    boundary, but rows stored before that check existed can still be odd, and
    a malformed entry must be skipped rather than abort the whole apply.

    Canonicalises onu_mac before assigning, same as add_customer,
    update_customer and apply_onu_label_matches -- this is otherwise the only
    writer of onu_mac_address that would store a device's string verbatim.
    An entry whose onu_mac does not canonicalise to a valid MAC is skipped:
    it cannot correspond to real hardware, and storing it unnormalised would
    both risk overflowing the column on a backend that enforces its length
    and stop matching get_onu_label_matches's "already linked" check.

    `tenant_id`: when given, scopes the customer lookup explicitly to this
    tenant via a plain filter_by, instead of tenant_query()'s JWT-derived
    current_tenant_id() -- required for a caller with no Flask-JWT in scope
    (the scheduler, or agent_post_result's agent-token auth). Omitted (every
    existing call site), behavior is identical to before this parameter
    existed.
    """
    if not isinstance(result, dict):
        return {'located': 0, 'moved': 0, 'unmatched': 0}

    customers_query = (
        Customer.query.filter_by(tenant_id=tenant_id)
        if tenant_id is not None else tenant_query(Customer)
    )
    by_cpe = {}
    for customer in customers_query.filter(
            Customer.cpe_mac_address.isnot(None)).all():
        by_cpe[_normalize_mac(customer.cpe_mac_address)] = customer

    located = moved = unmatched = 0
    now = datetime.utcnow()
    for raw_mac, entry in result.items():
        if not isinstance(entry, dict):
            continue
        onu_mac = _canonical_mac(entry.get('onu_mac'))
        if not onu_mac:
            continue
        customer = by_cpe.get(_normalize_mac(raw_mac))
        if customer is None:
            unmatched += 1
            continue
        if _normalize_mac(customer.onu_mac_address) != onu_mac:
            moved += 1
        customer.onu_mac_address = onu_mac
        customer.onu_last_seen_at = now
        located += 1
    db.session.commit()
    return {'located': located, 'moved': moved, 'unmatched': unmatched}


@app.route('/api/network-tree/olt/<int:device_id>/locate-customers', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def locate_customers(device_id):
    """Start a CPE-location walk. Writes nothing -- the apply step does that,
    so the agent (which may run the walk) never touches customer records."""
    device = tenant_query(NetworkDevice).filter_by(id=device_id).first()
    if not device:
        return jsonify({'message': 'Network device not found!'}), 404
    if device.device_type != 'vsol_olt':
        return jsonify({'error': 'That device is not an OLT'}), 400
    job, error = _create_device_job(device, 'cpe_locations')
    if error:
        return jsonify({'ok': False, 'message': error, 'job_id': None}), 200
    return jsonify({'ok': True, 'message': None, 'job_id': job.id}), 200


@app.route('/api/network-tree/olt/<int:device_id>/locate-customers/apply',
           methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def apply_customer_locations(device_id):
    """Second half of the two-call locate flow: authenticated as the logged-in
    admin (never the agent), this is the only path that writes a customer's
    remembered ONU. See _apply_cpe_locations for why a miss never clears."""
    device = tenant_query(NetworkDevice).filter_by(id=device_id).first()
    if not device:
        return jsonify({'message': 'Network device not found!'}), 404
    if device.device_type != 'vsol_olt':
        return jsonify({'error': 'That device is not an OLT'}), 400
    raw_job_id = (request.json or {}).get('job_id')
    try:
        job_id = int(raw_job_id)
    except (TypeError, ValueError):
        return jsonify({'message': 'Invalid job_id'}), 400
    job = tenant_query(NetworkAgentJob).filter_by(
        id=job_id, device_id=device.id, operation='cpe_locations').first()
    if not job:
        return jsonify({'message': 'Job not found'}), 404
    _expire_job_if_stale(job)
    if job.status != 'done' or job.error:
        return jsonify({'error': job.error or 'The locate is still running.'}), 400
    return jsonify(_apply_cpe_locations(job.result)), 200


# --- Geographic fibre map: read endpoints ------------------------------------
# The map never contacts a device. It renders from the OLT's last cached
# 'olt_status' walk, exactly like the tree above -- in direct mode a walk
# blocks the single synchronous gunicorn worker for ~13s, and this page is
# granted to field roles (network_view_required) who may reopen it repeatedly.
# See docs/superpowers/specs/2026-09-10-network-geo-fiber-map-design.md.

def _to_int_or_none(value):
    """Like vsol_olt._to_int, but None on failure rather than 0.

    This module's 0 has a specific meaning (ONU offline), so it must stay
    distinguishable from "the field was missing or unparsable" -- a
    default of 0 here would make the two indistinguishable and let an
    offline row silently pass the distance check's "was it reported at
    all" test.
    """
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


# All three are named constants, not literals: the real values can only be
# tuned once genuine placements exist, and the spec records why a single
# percentage cannot work at both ends of the range.
DISTANCE_CHECK_MIN_METRES = 100       # below this, ranging error dominates
DISTANCE_CHECK_FACTOR = 2.0           # chain must exceed reported by this much
DISTANCE_CHECK_MIN_GAP_METRES = 100   # ...AND by this many absolute metres


def _great_circle_metres(lat1, lon1, lat2, lon2):
    """Haversine. Plain stdlib -- no geo dependency for one formula."""
    radius = 6371000.0
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dp = p2 - p1
    dl = math.radians(float(lon2) - float(lon1))
    a = (math.sin(dp / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2)
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def _map_distance_warnings(nodes, onu_rows):
    """Flag ONUs whose traced chain is grossly longer than the OLT's reported
    distance -- a pin in the wrong village, not a pin across the street.

    Requires BOTH a proportional and an absolute overshoot. The factor stops
    it firing on long runs with legitimate slack; the absolute gap stops it
    firing on short runs where the OLT's fixed offset dominates (the owner
    reports 1m reading as 6m). Advisory only: never blocks a save.
    """
    by_id = {n.id: n for n in nodes}
    reported = {}
    for row in onu_rows or []:
        mac = row.get('mac_address')
        distance = _to_int_or_none(row.get('distance'))
        if mac and distance:      # 0 means "offline", not "at the OLT"
            reported[_normalize_mac(mac)] = distance

    warnings = []
    for node in sorted(nodes, key=lambda n: n.id):
        if node.kind != 'onu' or not node.onu_mac:
            continue
        distance = reported.get(_normalize_mac(node.onu_mac))
        if not distance or distance < DISTANCE_CHECK_MIN_METRES:
            continue

        # Walk to the root, summing spans. seen-set, not recursion: a cycle
        # would otherwise loop forever, and this must survive bad data.
        chain, current, seen = 0.0, node, {node.id}
        while current.parent_node_id and current.parent_node_id in by_id:
            parent = by_id[current.parent_node_id]
            if parent.id in seen:
                chain = None      # cyclic: no meaningful chain length
                break
            chain += _great_circle_metres(current.latitude, current.longitude,
                                          parent.latitude, parent.longitude)
            seen.add(parent.id)
            current = parent
        if chain is None:
            continue

        # The second clause is currently implied by the first: given the
        # floor guarantee above (distance >= DISTANCE_CHECK_MIN_METRES),
        # chain > distance * DISTANCE_CHECK_FACTOR algebraically forces
        # chain - distance > DISTANCE_CHECK_MIN_GAP_METRES, so it can never
        # be the deciding factor for any input that clears the floor with
        # today's constant values. It stays anyway: it becomes load-bearing
        # again the moment the floor is lowered or the factor is tuned below
        # 2.0 -- both explicitly expected once real placements exist -- and
        # together the two clauses are what make the rule safe at both ends
        # of the range (proportional for long runs, absolute for short ones).
        if (chain > distance * DISTANCE_CHECK_FACTOR
                and chain - distance > DISTANCE_CHECK_MIN_GAP_METRES):
            warnings.append({'node_id': node.id,
                             'chain_metres': int(round(chain)),
                             'reported_metres': distance})
    return warnings


def _map_onu_status(device):
    """{normalised_mac: 'online'|'offline'} from the OLT's newest genuinely
    successful walk, plus when that walk happened.

    Reuses _latest_results_by_device rather than re-querying, because that
    helper already encodes the filter this page depends on: status == 'done'
    AND error IS NULL AND result IS NOT NULL AND operation IN ('olt_status',
    'device_health'). A failed run is also stored as 'done', so without the
    error/result half of that filter the newest job after an outage would
    have result=None and this map would report every ONU as unknown while
    advancing its own freshness stamp.

    The operation half of the filter is broader than what this device can
    ever actually produce, but that is safe here specifically: _require_olt
    guarantees `device` is a vsol_olt, and DEVICE_TYPE_OPERATIONS['vsol_olt']
    does not include 'device_health' -- so _create_device_job can never have
    queued one for it, and the row _latest_results_by_device returns is
    always the 'olt_status' walk this function expects to parse below.

    Contacts nothing. The map is cache-first by design: in direct mode a walk
    blocks the single sync gunicorn worker ~13s, and this page is granted to
    field roles who may open it repeatedly.
    """
    latest = _latest_results_by_device([device]).get(device.id) or {}
    rows = latest.get('result') or []
    status = {}
    for row in rows:
        mac = row.get('mac_address')
        if not mac:
            continue
        status[_normalize_mac(mac)] = (
            'online' if row.get('status') == 'online' else 'offline')
    return status, latest.get('at'), rows


def _require_olt(device_id):
    """(device, error_response). Mirrors the existing refresh endpoint's
    checks so the map cannot be pointed at a CCR."""
    device = tenant_query(NetworkDevice).filter_by(id=device_id).first()
    if not device:
        return None, (jsonify({'message': 'Network device not found!'}), 404)
    if device.device_type != 'vsol_olt':
        return None, (jsonify({'error': 'That device is not an OLT'}), 400)
    return device, None


@app.route('/api/network-map/olts', methods=['GET'])
@jwt_required()
@network_view_required()
@require_module('network')
def get_network_map_olts():
    olts = (tenant_query(NetworkDevice)
            .filter_by(device_type='vsol_olt')
            .order_by(NetworkDevice.name).all())
    return jsonify([o.to_dict() for o in olts]), 200


@app.route('/api/network-map', methods=['GET'])
@jwt_required()
@network_view_required()
@require_module('network')
def get_network_map():
    device_id = request.args.get('olt_device_id', type=int)
    device, err = _require_olt(device_id)
    if err:
        return err
    nodes = (tenant_query(NetworkNode)
             .filter_by(olt_device_id=device.id)
             .order_by(NetworkNode.id).all())
    onu_status, last_result_at, rows = _map_onu_status(device)
    computed = _compute_map_status(nodes, onu_status)
    return jsonify({
        'nodes': [n.to_dict() for n in nodes],
        'onu_status': onu_status,
        'last_result_at': last_result_at,
        # `rows` is the same OLT walk _map_onu_status already parsed for
        # status; _map_distance_warnings re-reads it for each ONU's reported
        # distance rather than this endpoint re-querying or re-shaping it.
        'distance_warnings': _map_distance_warnings(nodes, rows),
        **computed,
    }), 200


@app.route('/api/network-map/unplaced-onus', methods=['GET'])
@jwt_required()
@network_view_required()
@require_module('network')
def get_unplaced_onus():
    device_id = request.args.get('olt_device_id', type=int)
    device, err = _require_olt(device_id)
    if err:
        return err
    _, _, rows = _map_onu_status(device)
    placed = {
        _normalize_mac(mac) for (mac,) in
        db.session.query(NetworkNode.onu_mac)
        .filter(NetworkNode.tenant_id == current_tenant_id(),
                NetworkNode.olt_device_id == device.id,
                NetworkNode.onu_mac.isnot(None)).all()
    }
    # rows is already enriched with customer matches -- _latest_results_by_device
    # (which _map_onu_status reuses) runs 'olt_status' results through
    # _resolve_onu_customers before returning them, so calling it again here
    # would just repeat the same full Customer table scan for no new data.
    unplaced = [row for row in rows
                if _normalize_mac(row.get('mac_address') or '') not in placed]
    return jsonify({'onus': unplaced}), 200


# --- Geographic fibre map: write endpoints -----------------------------------
# Create/update/delete a node. Unlike the reads above, these stay on
# admin_or_finance_required() -- see network_view_required()'s docstring:
# widening the read side to field roles must not widen who can rewrite the
# customer<->ONU mapping.

_MAX_FK_ID = 2 ** 63 - 1   # signed 64-bit ceiling shared by SQLite and Postgres


def _coerce_fk_id(raw):
    """(id_or_None, ok) for a foreign-key-shaped JSON value.

    ok=False means "present but not a valid id" and the caller must 400
    rather than let the value reach a query -- filter_by(id=...) resolves a
    JSON string fine via column affinity, but a later Python-side membership
    test (an `in` against a set of ints already loaded from the database)
    silently never matches a str, which is exactly how the cycle guard used
    to become a no-op (see FINDING 1). None means "absent", which is a
    legitimate value on its own -- e.g. a root node has no parent.

    A bool is rejected even though Python's bool is an int subclass -- a
    JSON true/false has no business becoming a row id (isinstance(True, int)
    is True and int(True) == 1, so without this a stray `true` would
    silently resolve to whatever row happens to have id 1). A float (12.7,
    or a whole-valued 12.0) is rejected outright rather than silently
    truncated by int().

    Also rejected: anything outside 1..2**63-1. No valid row id is ever zero
    or negative, so those are refused here rather than left to fall through
    to a "not found" lookup; and a value beyond a signed 64-bit int would
    otherwise reach the database query and blow up there instead (SQLite
    raises OverflowError, Postgres a DataError) -- a 400 here is cheaper and
    clearer than a 500 from the driver.

    This is deliberately not a hardened parser: int() on a string tolerates
    surrounding whitespace, a leading '+', and Unicode decimal digits (e.g.
    ' 5', '5 ', '+5', '٥') -- each still yields a genuine, in-range
    Python int, so the cycle guard and every downstream comparison behave
    correctly either way. That leniency is int()'s normal behaviour on
    well-formed numerals, not fuzzy or partial coercion, so it is left as-is.
    """
    if raw is None:
        return None, True
    if isinstance(raw, bool) or isinstance(raw, float):
        return None, False
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        try:
            value = int(raw)
        except ValueError:
            return None, False
    else:
        return None, False
    if not (0 < value <= _MAX_FK_ID):
        return None, False
    return value, True


def _node_descendant_ids(node_id, device_id):
    """Every id at or below node_id, so a reparent cannot build a cycle.
    Iterative with a seen-set: a cycle already in the data would make the
    recursive form loop forever, and this helper must be usable to repair one."""
    seen, frontier = {node_id}, [node_id]
    while frontier:
        rows = (db.session.query(NetworkNode.id)
                .filter(NetworkNode.tenant_id == current_tenant_id(),
                        NetworkNode.olt_device_id == device_id,
                        NetworkNode.parent_node_id.in_(frontier)).all())
        frontier = [r.id for r in rows if r.id not in seen]
        seen.update(frontier)
    return seen


def _validate_node_payload(payload, device_id, node=None):
    """(cleaned, error). `node` is the row being updated, or None on create."""
    kind = payload.get('kind', node.kind if node else None)
    if kind not in NODE_KINDS:
        return None, (jsonify({'message': f'kind must be one of {NODE_KINDS}'}), 400)

    cleaned = {'kind': kind}

    label = payload.get('label', node.label if node else None)
    if label is not None and not isinstance(label, str):
        return None, (jsonify({'message': 'label must be a string'}), 400)
    if not (label or '').strip():
        return None, (jsonify({'message': 'label is required'}), 400)
    cleaned['label'] = label.strip()[:100]

    for field, limit in (('latitude', 90.0), ('longitude', 180.0)):
        if field in payload or node is None:
            raw_value = payload.get(field)
            # float(True) is 1.0 and float(False) is 0.0 -- a bool has no
            # business becoming a coordinate, so it is rejected the same
            # way _coerce_fk_id rejects one as a row id. Without this,
            # {"latitude": true, "longitude": false} would 201 a node at a
            # confidently wrong 0N 1E on a map used to dispatch technicians.
            if isinstance(raw_value, bool):
                return None, (jsonify({'message': f'{field} must be a number'}), 400)
            try:
                value = float(raw_value)
            except (TypeError, ValueError):
                return None, (jsonify({'message': f'{field} must be a number'}), 400)
            if not -limit <= value <= limit:
                return None, (jsonify(
                    {'message': f'{field} must be between -{limit} and {limit}'}), 400)
            cleaned[field] = value

    # Parent: root has none, everything else must have one. Coerced to int
    # (or rejected) before anything below touches it -- filter_by(id=...)
    # resolves a JSON string parent_id fine via column affinity, but the
    # descendant-set membership test further down is a Python `in` against
    # a set[int] and silently never matches a str, making the cycle guard a
    # no-op (see FINDING 1).
    raw_parent_id = payload.get('parent_node_id',
                                node.parent_node_id if node else None)
    parent_id, parent_id_ok = _coerce_fk_id(raw_parent_id)
    if not parent_id_ok:
        return None, (jsonify({'message': 'parent_node_id must be an integer'}), 400)
    if kind == 'root':
        if parent_id is not None:
            return None, (jsonify({'message': 'a root node cannot have a parent'}), 400)
        existing_root = (tenant_query(NetworkNode)
                         .filter_by(olt_device_id=device_id, kind='root')
                         .filter(NetworkNode.id != (node.id if node else -1))
                         .first())
        if existing_root:
            return None, (jsonify(
                {'message': 'this OLT already has a root node'}), 400)
    else:
        if parent_id is None:
            return None, (jsonify(
                {'message': 'a non-root node requires a parent'}), 400)
        parent = (tenant_query(NetworkNode)
                  .filter_by(id=parent_id, olt_device_id=device_id).first())
        if not parent:
            return None, (jsonify({'message': 'parent node not found'}), 400)
        # Only worth walking the (possibly already-corrupt) tree when the
        # parent is actually changing -- a label- or coordinates-only PUT on
        # a node that already sits inside a cycle must still succeed, since
        # dragging a pin or renaming it is exactly how an operator repairs
        # one (see FINDING 6). An omitted key already lands here equal to
        # node.parent_node_id via the payload.get(...) default above, so
        # this one comparison covers both "key omitted" and "key resent
        # unchanged" without a separate `in payload` check.
        parent_changed = node is not None and parent_id != node.parent_node_id
        if parent_changed and parent_id in _node_descendant_ids(node.id, device_id):
            return None, (jsonify(
                {'message': 'cannot reparent a node under itself or its own '
                            'descendant -- that would create a cycle'}), 400)
    cleaned['parent_node_id'] = parent_id

    # MAC: required on an ONU, forbidden otherwise, unique per OLT. Only
    # actually re-validated/re-canonicalised when it is changing -- the same
    # gating the parent/cycle check above uses, and for the same reason (see
    # FINDING 7): a corrupt *stored* MAC (predating _canonical_mac's
    # invariant, or written some other way) must not block an unrelated
    # label- or coordinates-only edit, since dragging a pin or renaming a
    # node is exactly how an operator would go on to fix that very data. As
    # with parent_node_id, an omitted key already lands here equal to the
    # stored value via the payload.get(...) default below, so comparing
    # against that covers both "key omitted" and "key resent unchanged".
    raw_mac = payload.get('onu_mac', node.onu_mac if node else None)
    mac_changing = node is None or raw_mac != node.onu_mac
    if kind == 'onu':
        if not raw_mac:
            return None, (jsonify(
                {'message': 'an ONU node requires onu_mac'}), 400)
        if not mac_changing:
            # Pass the stored value through as-is -- it already lives in the
            # database, valid or not, and this request isn't touching it.
            cleaned['onu_mac'] = raw_mac
        else:
            mac = _canonical_mac(raw_mac)
            if not mac:
                return None, (jsonify({'message': 'onu_mac is not a valid MAC'}), 400)
            # Compare normalised on both sides. The stored column can hold
            # whatever separator/case style it was first entered with, so a
            # raw string match against it (as before) misses a clash that
            # only differs in separator style -- exactly what
            # get_unplaced_onus already guards against on the read side (see
            # FINDING 2). The per-OLT node count is small (well under a
            # hundred), so fetching the candidate rows and comparing with
            # _normalize_mac in Python is simpler and no less correct than a
            # SQL-side collation trick.
            candidates = (tenant_query(NetworkNode)
                          .filter_by(olt_device_id=device_id)
                          .filter(NetworkNode.onu_mac.isnot(None))
                          .filter(NetworkNode.id != (node.id if node else -1))
                          .all())
            clash = next((c for c in candidates
                          if _normalize_mac(c.onu_mac) == _normalize_mac(mac)), None)
            if clash:
                return None, (jsonify(
                    {'message': f'that ONU is already placed as "{clash.label}"'}), 400)
            cleaned['onu_mac'] = mac
    else:
        if raw_mac:
            return None, (jsonify(
                {'message': f'a {kind} node cannot carry onu_mac'}), 400)
        cleaned['onu_mac'] = None

    return cleaned, None


@app.route('/api/network-map/nodes', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def create_network_node():
    payload = request.json or {}
    # Coerced the same way and for the same reason as parent_node_id (see
    # FINDING 1) -- this was a bare payload.get(...), so a JSON string
    # device id resolved in _require_olt's own filter_by(id=...) via column
    # affinity, leaving the same latent foot-gun the parent lookup had.
    device_id, device_id_ok = _coerce_fk_id(payload.get('olt_device_id'))
    if not device_id_ok:
        return jsonify({'message': 'olt_device_id must be an integer'}), 400
    device, err = _require_olt(device_id)
    if err:
        return err
    cleaned, err = _validate_node_payload(payload, device.id, node=None)
    if err:
        return err
    node = new_for_tenant(NetworkNode, olt_device_id=device.id, **cleaned)
    db.session.add(node)
    db.session.commit()
    return jsonify(node.to_dict()), 201


@app.route('/api/network-map/nodes/<int:node_id>', methods=['PUT'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def update_network_node(node_id):
    node = tenant_query(NetworkNode).filter_by(id=node_id).first()
    if not node:
        return jsonify({'message': 'Node not found!'}), 404
    cleaned, err = _validate_node_payload(request.json or {},
                                          node.olt_device_id, node=node)
    if err:
        return err
    for field, value in cleaned.items():
        setattr(node, field, value)
    db.session.commit()
    return jsonify(node.to_dict()), 200


@app.route('/api/network-map/nodes/<int:node_id>', methods=['DELETE'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def delete_network_node(node_id):
    node = tenant_query(NetworkNode).filter_by(id=node_id).first()
    if not node:
        return jsonify({'message': 'Node not found!'}), 404
    children = tenant_query(NetworkNode).filter_by(parent_node_id=node.id).all()
    if children:
        names = ', '.join(sorted(c.label for c in children))
        return jsonify({'message':
                        f'Cannot delete "{node.label}" -- it still carries: {names}. '
                        f'Delete or reparent those first.'}), 409
    db.session.delete(node)
    db.session.commit()
    return jsonify({'message': 'Node deleted'}), 200


# --- Live actions on a customer's PPPoE secret (Concept B). Staff-triggered
# only -- nothing in the app calls these automatically off a billing rule. ---

def _customer_network_context(customer_id):
    """Shared lookup for the 3 routes below. Returns (customer, device,
    error_response) -- error_response is a ready-to-return (body, status)
    tuple when the customer/device/link isn't valid, else None."""
    customer = tenant_query(Customer).filter_by(id=customer_id).first()
    if not customer:
        return None, None, ({'message': 'Customer not found!'}, 404)
    if not customer.network_device_id or not customer.pppoe_username:
        return None, None, ({'error': 'Customer is not linked to a network device.'}, 400)
    device = tenant_query(NetworkDevice).filter_by(id=customer.network_device_id).first()
    if not device:
        return None, None, ({'error': 'Linked network device not found.'}, 404)
    return customer, device, None

@app.route('/api/customers/<int:customer_id>/network-status', methods=['POST'])
@jwt_required()
@require_module('network')
def get_customer_network_status(customer_id):
    """Queue the two reads that describe a customer's PPPoE state.

    POST, not GET, because it now creates jobs. Two jobs rather than one
    combined operation: a new operation would have to be added to the on-prem
    agent, forcing the owner to hand-copy files onto the box, whereas
    secret_status and active_session already ship in it.

    In direct mode both jobs come back already terminal, so the caller's first
    poll answers immediately and the frontend needs only one code path. In
    agent mode the agent handles one job per 2-second poll, so a status check
    resolves in up to about four seconds.
    """
    customer, device, err = _customer_network_context(customer_id)
    if err:
        return jsonify(err[0]), err[1]

    params = {'pppoe_username': customer.pppoe_username}
    secret_job, error = _create_device_job(device, 'secret_status', params)
    if error:
        return jsonify({'ok': False, 'message': error, 'jobs': None}), 200
    session_job, error = _create_device_job(device, 'active_session', params)
    if error:
        # _create_device_job already committed secret_job as a real row (it
        # commits internally), but its id is discarded by the early return
        # below -- the browser never learns it exists and so never polls it.
        # _prune_stale_agent_jobs only reaps terminal jobs ('done'/'failed'/
        # 'expired'), never 'pending' ones, so left alone this would sit as
        # live queued work until the agent eventually claims it and produces
        # a result nobody reads. Delete it explicitly: that first commit
        # already happened and can't be rolled back from here, so this needs
        # its own delete and its own commit.
        db.session.delete(secret_job)
        db.session.commit()
        return jsonify({'ok': False, 'message': error, 'jobs': None}), 200

    return jsonify({'ok': True, 'message': None,
                    'jobs': {'secret': secret_job.id,
                             'session': session_job.id}}), 200

def _perform_customer_write(customer_id, action):
    """Shared body of network-suspend and network-unsuspend.

    Direct mode runs the connector inline and records a terminal audit row.
    Agent mode queues the matching operation and records a 'queued' row that
    agent_post_result completes. Both return the same shape so the frontend has
    one code path.
    """
    customer, device, err = _customer_network_context(customer_id)
    if err:
        return jsonify(err[0]), err[1]

    enable = action == 'unsuspend'
    operation = 'unsuspend_secret' if enable else 'suspend_secret'
    username = get_jwt_identity()
    user = User.query.filter_by(username=username).first() if username else None
    user_id = user.id if user else None
    # get_jwt_identity() IS the username, so falling back to it on a lookup
    # miss costs nothing when the lookup succeeds (same value either way) and
    # matters when it doesn't: a staff account deleted after its token was
    # issued (tokens last JWT_ACCESS_TOKEN_EXPIRES=8h, config.py) used to
    # collapse both user_id and requester_name to None -- exactly the
    # encoding NetworkWriteAudit reserves for "nobody clicked it, this was
    # the automatic payment restore" (see _record_write_audit's docstring),
    # making a human's suspend/unsuspend indistinguishable from the automatic
    # one for up to 8 hours after their account is gone.
    requester_name = user.username if user else username

    if _tenant_access_mode() == 'agent':
        allowed, why = _agent_can_write(tenant_query(NetworkAgent).first())
        if not allowed:
            return jsonify({'ok': False, 'message': why, 'job_id': None}), 200
        job, error = _create_device_job(
            device, operation, {'pppoe_username': customer.pppoe_username},
            commit=False)
        if error:
            return jsonify({'ok': False, 'message': error, 'job_id': None}), 200
        _record_write_audit(customer, device, action, 'queued',
                            job_id=job.id, user_id=user_id, username=requester_name)
        db.session.commit()
        return jsonify({'ok': True, 'message': None, 'job_id': job.id}), 200

    ok, message = mikrotik.set_secret_enabled(device, customer.pppoe_username, enable)
    _record_write_audit(customer, device, action, 'ok' if ok else 'failed',
                        message=message, user_id=user_id, username=requester_name)
    db.session.commit()
    return jsonify({'ok': ok, 'message': message, 'job_id': None}), (200 if ok else 502)


@app.route('/api/customers/<int:customer_id>/network-suspend', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def suspend_customer_network(customer_id):
    return _perform_customer_write(customer_id, 'suspend')


@app.route('/api/customers/<int:customer_id>/network-unsuspend', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@require_module('network')
def unsuspend_customer_network(customer_id):
    return _perform_customer_write(customer_id, 'unsuspend')


# --- NEW: API Endpoints for Suppliers ---

@app.route('/api/suppliers', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_suppliers():
    suppliers = tenant_query(Supplier).order_by(Supplier.name).all()
    return jsonify([s.to_dict() for s in suppliers])

@app.route('/api/suppliers', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
def add_supplier():
    data = request.json
    try:
        new_supplier = Supplier(
            name=data['name'],
            phone=data.get('phone', ''),
            address=data.get('address', ''),
            notes=data.get('notes', '')
        )
        db.session.add(new_supplier)
        db.session.commit()
        return jsonify(new_supplier.to_dict()), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/suppliers/<int:supplier_id>', methods=['PUT'])
@jwt_required()
@admin_or_finance_required()
def update_supplier(supplier_id):
    data = request.json
    supplier = tenant_query(Supplier).filter_by(id=supplier_id).first()
    if not supplier:
        return jsonify({'message': 'Supplier not found!'}), 404

    supplier.name = data.get('name', supplier.name)
    supplier.phone = data.get('phone', supplier.phone)
    supplier.address = data.get('address', supplier.address)
    supplier.notes = data.get('notes', supplier.notes)
    if 'balance' in data and data['balance'] is not None and data['balance'] != '':
        _adjust_balance(supplier, 'supplier', data['balance'], data)

    db.session.commit()
    return jsonify(supplier.to_dict()), 200

@app.route('/api/suppliers/<int:supplier_id>', methods=['DELETE'])
@jwt_required()
@admin_or_finance_required()
def delete_supplier(supplier_id):
    try:
        supplier = tenant_query(Supplier).filter_by(id=supplier_id).first()
        if not supplier:
            return jsonify({'message': 'Supplier not found!'}), 404

        # Check if supplier has linked expenses or payments
        if tenant_query(Expense).filter_by(supplier_id=supplier.id).first():
            return jsonify({'error': 'Cannot delete supplier with linked expenses.'}), 400
            
        if tenant_query(SupplierPayment).filter_by(supplier_id=supplier.id).first():
            return jsonify({'error': 'Cannot delete supplier with existing payments.'}), 400

        db.session.delete(supplier)
        db.session.commit()
        return jsonify({'message': 'Supplier deleted successfully!'}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/suppliers/<int:supplier_id>/payments', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_supplier_payments(supplier_id):
    payments = tenant_query(SupplierPayment).filter_by(supplier_id=supplier_id).order_by(SupplierPayment.payment_date.desc()).all()
    return jsonify([p.to_dict() for p in payments])

@app.route('/api/suppliers/<int:supplier_id>/payments', methods=['POST'])
@jwt_required()
@admin_or_finance_required()
@no_double_submit
def record_supplier_payment(supplier_id):
    data = request.json
    supplier = tenant_query(Supplier).filter_by(id=supplier_id).first()
    if not supplier:
        return jsonify({'message': 'Supplier not found!'}), 404

    try:
        amount = _parse_positive_amount(data.get('amount'), 'Amount')
    except ValueError:  # missing, not a number, NaN/inf, zero or negative
        return jsonify({'error': 'Amount must be positive'}), 400

    try:
        # Reduce the balance
        method, note = data.get('payment_method', ''), data.get('reference_note', '')
        payment_date = (datetime.strptime(data['payment_date'], '%Y-%m-%d')
                        if data.get('payment_date') else _tenant_today_dt())
        closed = _assert_day_open(_cal_day(payment_date))
        if closed:
            return closed
        label = f"Payment recorded ({method})" if method else 'Payment recorded'
        _note_balance_reason(supplier, f"{label}: {note}" if note else label)
        supplier.balance -= amount
        
        new_payment = SupplierPayment(
            supplier_id=supplier.id,
            amount=amount,
            payment_method=data.get('payment_method', ''),
            reference_note=data.get('reference_note', ''),
            paid_via=_paid_via(data),
            payment_date=payment_date,
        )

        db.session.add(new_payment)
        db.session.commit()
        
        return jsonify({'message': 'Payment recorded successfully!', 'supplier': supplier.to_dict(), 'payment': new_payment.to_dict()}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


def _admin_only_error():
    """403 response unless the caller holds 'admin' (checked by membership,
    so a combined role like 'admin,finance' counts -- unlike admin_required(),
    which compares the whole role string)."""
    if 'admin' not in _jwt_roles():
        return jsonify({'error': 'Only an administrator can change a recorded supplier payment.'}), 403
    return None


@app.route('/api/suppliers/<int:supplier_id>/payments/<int:payment_id>', methods=['PUT'])
@jwt_required()
def update_supplier_payment(supplier_id, payment_id):
    """Admin-only correction of a recorded supplier payment. The supplier's
    balance moves by the difference, so it stays what it would have been had
    the payment been entered correctly the first time."""
    denied = _admin_only_error()
    if denied:
        return denied
    payment = tenant_query(SupplierPayment).filter_by(id=payment_id, supplier_id=supplier_id).first()
    if not payment:
        return jsonify({'message': 'Payment not found!'}), 404
    supplier = tenant_query(Supplier).filter_by(id=supplier_id).first()
    data = request.json or {}
    new_day = None
    if data.get('payment_date'):
        try:
            new_day = _cal_day(datetime.strptime(data['payment_date'], '%Y-%m-%d'))
        except ValueError:
            return jsonify({'error': 'Invalid payment_date. Use YYYY-MM-DD.'}), 400
    closed = _assert_day_open(_cal_day(payment.payment_date), new_day)
    if closed:
        return closed
    try:
        if 'amount' in data:
            try:
                new_amount = _parse_positive_amount(data['amount'])
            except ValueError as ve:
                return jsonify({'error': str(ve)}), 400
            # Paying reduced the balance by the old amount; undo that, apply the new one.
            _note_balance_reason(supplier, f"Payment edited: {float(payment.amount):.2f} -> {new_amount:.2f}")
            supplier.balance = float(supplier.balance or 0) + float(payment.amount) - new_amount
            payment.amount = new_amount
        if data.get('payment_date'):
            try:
                payment.payment_date = datetime.strptime(data['payment_date'], '%Y-%m-%d')
            except ValueError:
                return jsonify({'error': 'Invalid payment_date. Use YYYY-MM-DD.'}), 400
        if 'payment_method' in data:
            payment.payment_method = data['payment_method'] or ''
        if 'reference_note' in data:
            payment.reference_note = data['reference_note'] or ''
        payment.paid_via = _paid_via(data, payment.paid_via)
        db.session.commit()
        return jsonify({'message': 'Payment updated.', 'supplier': supplier.to_dict(), 'payment': payment.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


@app.route('/api/suppliers/<int:supplier_id>/payments/<int:payment_id>', methods=['DELETE'])
@jwt_required()
def delete_supplier_payment(supplier_id, payment_id):
    """Admin-only removal of a recorded supplier payment; the amount goes back
    onto the supplier's balance owed."""
    denied = _admin_only_error()
    if denied:
        return denied
    payment = tenant_query(SupplierPayment).filter_by(id=payment_id, supplier_id=supplier_id).first()
    if not payment:
        return jsonify({'message': 'Payment not found!'}), 404
    supplier = tenant_query(Supplier).filter_by(id=supplier_id).first()
    closed = _assert_day_open(_cal_day(payment.payment_date))
    if closed:
        return closed
    try:
        _note_balance_reason(supplier, f"Payment deleted ({float(payment.amount):.2f})")
        supplier.balance = float(supplier.balance or 0) + float(payment.amount)
        db.session.delete(payment)
        db.session.commit()
        return jsonify({'message': 'Payment deleted.', 'supplier': supplier.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


@app.route('/api/suppliers/<int:supplier_id>/history', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_supplier_history(supplier_id):
    supplier = tenant_query(Supplier).filter_by(id=supplier_id).first()
    if not supplier:
        return jsonify({'message': 'Supplier not found!'}), 404

    history = []
    # 1. Credit Purchases (Expenses)
    credit_expenses = tenant_query(Expense).filter_by(supplier_id=supplier_id, is_credit=True).all()
    for exp in credit_expenses:
        history.append({
            'id': f"exp_{exp.id}",
            'type': 'credit_purchase',
            'title': 'Items Purchased on Credit',
            'description': exp.description,
            'amount': float(exp.amount),
            'date': exp.date.strftime('%Y-%m-%d %H:%M:%S')
        })

    # 2. Payments Made
    payments = tenant_query(SupplierPayment).filter_by(supplier_id=supplier_id).all()
    for p in payments:
        history.append({
            'id': f"pay_{p.id}",
            'type': 'payment',
            'payment_id': p.id,
            'title': f"Payment Made ({p.payment_method})" if p.payment_method else "Payment Made",
            'description': p.reference_note or 'Payment to supplier',
            'payment_method': p.payment_method,
            'reference_note': p.reference_note,
            'amount': -float(p.amount),
            'date': p.payment_date.strftime('%Y-%m-%d %H:%M:%S')
        })

    history.sort(key=lambda x: x['date'], reverse=True)
    return jsonify({
        'supplier': supplier.to_dict(),
        'history': history
    }), 200


@app.route('/api/suppliers/<int:supplier_id>/balance-log', methods=['GET'])
@jwt_required()
@admin_or_finance_required()
def get_supplier_balance_log(supplier_id):
    if not tenant_query(Supplier).filter_by(id=supplier_id).first():
        return jsonify({'message': 'Supplier not found!'}), 404
    logs = tenant_query(BalanceLog).filter_by(supplier_id=supplier_id).order_by(
        BalanceLog.created_at.desc(), BalanceLog.id.desc()).all()
    return jsonify([l.to_dict() for l in logs]), 200


@app.route('/api/suppliers/<int:supplier_id>/fix-balance', methods=['PUT'])
@jwt_required()
@admin_or_finance_required()
def fix_supplier_balance(supplier_id):
    data = request.json
    supplier = tenant_query(Supplier).filter_by(id=supplier_id).first()
    if not supplier:
        return jsonify({'message': 'Supplier not found!'}), 404

    if 'balance' not in data:
        return jsonify({'error': 'New balance is required'}), 400

    _adjust_balance(supplier, 'supplier', data['balance'], data)
    db.session.commit()
    return jsonify({'message': 'Supplier balance fixed successfully!', 'supplier': supplier.to_dict()}), 200


# --- NEW: API Endpoints for Employees (Payroll) ---

@app.route('/api/employees', methods=['GET'])
@admin_required()
def get_employees():
    employees = tenant_query(Employee).order_by(Employee.name).all()
    return jsonify([e.to_dict() for e in employees])

@app.route('/api/employees', methods=['POST'])
@admin_required()
def add_employee():
    data = request.json
    try:
        if not data.get('name'):
            return jsonify({'error': 'Name is required'}), 400

        user_id = None
        if data.get('user_id') not in (None, ''):
            user = tenant_query(User).filter_by(id=int(data['user_id'])).first()
            if not user:
                return jsonify({'error': 'Linked user not found'}), 400
            user_id = user.id

        new_employee = Employee(
            name=data['name'],
            monthly_salary=float(data.get('monthly_salary', 0) or 0),
            hire_date=datetime.strptime(data['hire_date'], '%Y-%m-%d') if data.get('hire_date') else datetime.utcnow(),
            accrual_start=datetime.utcnow(),  # no back-pay for a hire date in the past
            active=data.get('active', True),
            user_id=user_id,
            notes=data.get('notes', '')
        )
        db.session.add(new_employee)
        db.session.commit()
        recalculate_estimated_profit(current_tenant_id())  # payroll is part of the estimate
        return jsonify(new_employee.to_dict()), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/employees/<int:employee_id>', methods=['PUT'])
@admin_required()
def update_employee(employee_id):
    data = request.json
    employee = tenant_query(Employee).filter_by(id=employee_id).first()
    if not employee:
        return jsonify({'message': 'Employee not found!'}), 404

    try:
        if 'user_id' in data:
            if data['user_id'] in (None, ''):
                employee.user_id = None
            else:
                user = tenant_query(User).filter_by(id=int(data['user_id'])).first()
                if not user:
                    return jsonify({'error': 'Linked user not found'}), 400
                employee.user_id = user.id

        employee.name = data.get('name', employee.name)
        employee.monthly_salary = float(data.get('monthly_salary', employee.monthly_salary))
        if data.get('hire_date'):
            employee.hire_date = datetime.strptime(data['hire_date'], '%Y-%m-%d')
        was_active = bool(employee.active)
        employee.active = data.get('active', employee.active)
        if employee.active and not was_active:
            # Reactivated: the months spent inactive are not owed.
            employee.accrual_start = datetime.utcnow()
        employee.notes = data.get('notes', employee.notes)
        if 'balance' in data and data['balance'] is not None and data['balance'] != '':
            _adjust_balance(employee, 'employee', data['balance'], data)

        db.session.commit()
        recalculate_estimated_profit(current_tenant_id())  # salary/active/hire date feed the estimate
        return jsonify(employee.to_dict()), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/employees/<int:employee_id>', methods=['DELETE'])
@admin_required()
def delete_employee(employee_id):
    try:
        employee = tenant_query(Employee).filter_by(id=employee_id).first()
        if not employee:
            return jsonify({'message': 'Employee not found!'}), 404

        if tenant_query(SalaryCharge).filter_by(employee_id=employee.id).first():
            return jsonify({'error': 'Cannot delete employee with linked salary charges.'}), 400

        if tenant_query(SalaryPayment).filter_by(employee_id=employee.id).first():
            return jsonify({'error': 'Cannot delete employee with existing payments.'}), 400

        db.session.delete(employee)
        db.session.commit()
        recalculate_estimated_profit(current_tenant_id())
        return jsonify({'message': 'Employee deleted successfully!'}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/employees/<int:employee_id>/charges', methods=['GET'])
@admin_required()
def get_employee_charges(employee_id):
    charges = tenant_query(SalaryCharge).filter_by(employee_id=employee_id).order_by(SalaryCharge.date.desc()).all()
    return jsonify([c.to_dict() for c in charges])

@app.route('/api/employees/<int:employee_id>/charges', methods=['POST'])
@admin_required()
@no_double_submit
def add_employee_charge(employee_id):
    data = request.json
    employee = tenant_query(Employee).filter_by(id=employee_id).first()
    if not employee:
        return jsonify({'message': 'Employee not found!'}), 404

    charge_type = data.get('type')
    if charge_type not in ('salary', 'bonus', 'deduction'):
        return jsonify({'error': "type must be 'salary', 'bonus', or 'deduction'"}), 400

    try:
        amount = _parse_positive_amount(data.get('amount'), 'Amount')
    except ValueError:  # missing, not a number, NaN/inf, zero or negative
        return jsonify({'error': 'Amount must be positive'}), 400

    try:
        charge_date = datetime.strptime(data['date'], '%Y-%m-%d') if data.get('date') else datetime.utcnow()
        period = data.get('period') or charge_date.strftime('%Y-%m')

        new_charge = SalaryCharge(
            employee_id=employee.id,
            type=charge_type,
            amount=amount,
            period=period,
            date=charge_date,
            reason=data.get('reason', '')
        )
        db.session.add(new_charge)

        # Salary/bonus increase what's owed; a deduction reduces it (may go negative).
        if charge_type == 'deduction':
            employee.balance -= amount
        else:
            employee.balance += amount

        db.session.commit()
        return jsonify({'charge': new_charge.to_dict(), 'employee': employee.to_dict()}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

def _is_latest_salary_charge(charge):
    latest = tenant_query(SalaryCharge).filter_by(employee_id=charge.employee_id, type='salary') \
        .order_by(SalaryCharge.date.desc(), SalaryCharge.id.desc()).first()
    return bool(latest and latest.id == charge.id)


def _charge_balance_effect(charge_type, amount):
    """What a charge does to Employee.balance: salary/bonus add, deduction subtracts."""
    return -float(amount) if charge_type == 'deduction' else float(amount)


@app.route('/api/employees/<int:employee_id>/charges/<int:charge_id>', methods=['PUT'])
@admin_required()
def update_employee_charge(employee_id, charge_id):
    """Correct a salary/bonus/deduction entry. The balance is moved by the
    difference (old effect undone, new one applied), so it stays equal to what
    it would be had the entry been right the first time. A salary charge may
    be set to 0 to void a month without deleting it (see delete below)."""
    employee = tenant_query(Employee).filter_by(id=employee_id).first()
    charge = tenant_query(SalaryCharge).filter_by(id=charge_id, employee_id=employee_id).first()
    if not employee or not charge:
        return jsonify({'message': 'Charge not found!'}), 404
    data = request.json or {}
    new_type = data.get('type', charge.type)
    if new_type not in ('salary', 'bonus', 'deduction'):
        return jsonify({'error': "type must be 'salary', 'bonus', or 'deduction'"}), 400
    try:
        new_amount = float(data['amount']) if 'amount' in data else float(charge.amount)
    except (TypeError, ValueError):
        return jsonify({'error': 'Amount must be a number'}), 400
    if not math.isfinite(new_amount) or new_amount < 0 or (new_amount == 0 and new_type != 'salary'):
        return jsonify({'error': 'Amount must be positive (a salary charge may be 0 to void that month).'}), 400
    if 'period' in data and data['period'] and not re.fullmatch(r'\d{4}-\d{2}', str(data['period'])):
        return jsonify({'error': 'period must be YYYY-MM'}), 400
    if charge.type == 'salary' and new_type != 'salary' and _is_latest_salary_charge(charge):
        # Same reason the latest salary charge can't be deleted (see below).
        return jsonify({'error': "This is the latest salary charge; the monthly accrual would recreate it. "
                                 "Edit its amount to 0 instead, or deactivate the employee."}), 400
    try:
        employee.balance = (float(employee.balance or 0)
                            - _charge_balance_effect(charge.type, charge.amount)
                            + _charge_balance_effect(new_type, new_amount))
        charge.type = new_type
        charge.amount = new_amount
        if data.get('period'):
            charge.period = data['period']
        if 'reason' in data:
            charge.reason = data['reason'] or ''
        db.session.commit()
        return jsonify({'charge': charge.to_dict(), 'employee': employee.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


@app.route('/api/employees/<int:employee_id>/charges/<int:charge_id>', methods=['DELETE'])
@admin_required()
def delete_employee_charge(employee_id, charge_id):
    """Remove a charge and undo its effect on the balance. The employee's
    LATEST salary charge can't be deleted: the monthly accrual resumes from
    it, so deleting it would just recreate it on the next daily run -- set its
    amount to 0 instead (or deactivate the employee to stop accruals)."""
    employee = tenant_query(Employee).filter_by(id=employee_id).first()
    charge = tenant_query(SalaryCharge).filter_by(id=charge_id, employee_id=employee_id).first()
    if not employee or not charge:
        return jsonify({'message': 'Charge not found!'}), 404
    if charge.type == 'salary':
        latest = tenant_query(SalaryCharge).filter_by(employee_id=employee_id, type='salary') \
            .order_by(SalaryCharge.date.desc(), SalaryCharge.id.desc()).first()
        if latest and latest.id == charge.id:
            return jsonify({'error': "This is the latest salary charge; the monthly accrual would recreate it. "
                                     "Edit its amount to 0 instead, or deactivate the employee."}), 400
    try:
        employee.balance = float(employee.balance or 0) - _charge_balance_effect(charge.type, charge.amount)
        db.session.delete(charge)
        db.session.commit()
        return jsonify({'message': 'Charge deleted.', 'employee': employee.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400


@app.route('/api/employees/<int:employee_id>/payments', methods=['GET'])
@admin_required()
def get_employee_payments(employee_id):
    # Payments made from here on are Expense rows (see record_employee_payment);
    # legacy SalaryPayment rows predate that and are merged in for continuity.
    payments = tenant_query(Expense).filter_by(employee_id=employee_id).order_by(Expense.date.desc()).all()
    legacy = tenant_query(SalaryPayment).filter_by(employee_id=employee_id).order_by(SalaryPayment.payment_date.desc()).all()
    combined = [p.to_dict() for p in payments] + [p.to_dict() for p in legacy]
    # Expense.to_dict() keys its date 'date'; SalaryPayment.to_dict() keys it
    # 'payment_date' -- normalize just for sorting the merged list.
    combined.sort(key=lambda p: p.get('date') or p.get('payment_date'), reverse=True)
    return jsonify(combined)

@app.route('/api/employees/<int:employee_id>/payments', methods=['POST'])
@admin_required()
@no_double_submit
def record_employee_payment(employee_id):
    data = request.json
    employee = tenant_query(Employee).filter_by(id=employee_id).first()
    if not employee:
        return jsonify({'message': 'Employee not found!'}), 404

    try:
        amount = _parse_positive_amount(data.get('amount'), 'Amount')
    except ValueError:  # missing, not a number, NaN/inf, zero or negative
        return jsonify({'error': 'Amount must be positive'}), 400

    try:
        is_advance = bool(data.get('is_advance', False))
        method = data.get('method', '')
        note = data.get('note', '')
        default_description = f"{'Advance' if is_advance else 'Salary'} paid to {employee.name}"
        if method:
            default_description += f' via {method}'

        payroll_category = get_or_create_payroll_category(current_tenant_id())

        payment_date = (datetime.strptime(data['payment_date'], '%Y-%m-%d')
                         if data.get('payment_date') else _tenant_today_dt())
        closed = _assert_day_open(_cal_day(payment_date))
        if closed:
            return closed

        # Recorded as a real Expense (not a separate SalaryPayment row) so a
        # payment made from here and one made from the Expenses page's "Add
        # Expense" form (category Payroll) are the exact same kind of record --
        # one source of truth, so reports never have to guess where to look.
        new_expense = new_for_tenant(
            Expense,
            category_id=payroll_category.id,
            employee_id=employee.id,
            amount=amount,
            description=note or default_description,
            date=payment_date,
            is_credit=False,
            is_advance=is_advance,
            paid_via=_paid_via(data),
        )
        db.session.add(new_expense)

        # Reduce the balance (an advance can push this negative -- next month's
        # accrual eats into it automatically).
        employee.balance -= amount

        db.session.commit()

        return jsonify({'message': 'Payment recorded successfully!', 'employee': employee.to_dict(), 'payment': new_expense.to_dict()}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400

@app.route('/api/employees/<int:employee_id>/history', methods=['GET'])
@admin_required()
def get_employee_history(employee_id):
    employee = tenant_query(Employee).filter_by(id=employee_id).first()
    if not employee:
        return jsonify({'message': 'Employee not found!'}), 404

    history = []
    charge_titles = {'salary': 'Salary Accrued', 'bonus': 'Bonus', 'deduction': 'Deduction'}
    charges = tenant_query(SalaryCharge).filter_by(employee_id=employee_id).all()
    for c in charges:
        title = charge_titles[c.type]
        history.append({
            'id': f"chg_{c.id}",
            'charge_id': c.id,
            'period': c.period,
            'reason': c.reason,
            'raw_amount': float(c.amount),
            'type': c.type,
            'title': title,
            'description': c.reason or title,
            'amount': -float(c.amount) if c.type == 'deduction' else float(c.amount),
            'date': c.date.strftime('%Y-%m-%d %H:%M:%S')
        })

    # Payments made from here on are real Expense rows (see record_employee_payment
    # / add_expense) -- one source of truth shared with the Expenses page.
    payments = tenant_query(Expense).filter_by(employee_id=employee_id).all()
    for p in payments:
        history.append({
            'id': f"exp_{p.id}",
            'type': 'advance' if p.is_advance else 'payment',
            'title': 'Advance Paid' if p.is_advance else 'Payment Made',
            'description': p.description,
            'amount': -float(p.amount),
            'date': p.date.strftime('%Y-%m-%d %H:%M:%S')
        })

    # Payments made before this became Expense-based still have to show up.
    legacy_payments = tenant_query(SalaryPayment).filter_by(employee_id=employee_id).all()
    for p in legacy_payments:
        history.append({
            'id': f"pay_{p.id}",
            'type': 'advance' if p.is_advance else 'payment',
            'title': 'Advance Paid' if p.is_advance else (f"Payment Made ({p.method})" if p.method else "Payment Made"),
            'description': p.note or ('Salary advance' if p.is_advance else 'Salary payment'),
            'amount': -float(p.amount),
            'date': p.payment_date.strftime('%Y-%m-%d %H:%M:%S')
        })

    history.sort(key=lambda x: x['date'], reverse=True)
    return jsonify({
        'employee': employee.to_dict(),
        'history': history
    }), 200


@app.route('/api/employees/<int:employee_id>/fix-balance', methods=['PUT'])
@admin_required()
def fix_employee_balance(employee_id):
    data = request.json
    employee = tenant_query(Employee).filter_by(id=employee_id).first()
    if not employee:
        return jsonify({'message': 'Employee not found!'}), 404

    if 'balance' not in data:
        return jsonify({'error': 'New balance is required'}), 400

    _adjust_balance(employee, 'employee', data['balance'], data)
    db.session.commit()
    return jsonify({'message': 'Employee balance fixed successfully!', 'employee': employee.to_dict()}), 200


# ---------------------------------------------------------------------------
# Customer Service AI Agent Tool Endpoints (Multi-Tenant & ElevenLabs Compatible)
# ---------------------------------------------------------------------------

@app.route('/api/cs-agent/config', methods=['GET', 'POST'])
def cs_agent_config():
    """Returns or updates CS agent configuration. Admin-UI-only endpoint --
    both GET and POST require a real JWT and always resolve tenant_id from
    its claims (never from a query-string/body tenant_id), since the GET
    response includes a tenant's own Gemini API key (masked; see
    _mask_secret_key) and other tenant-private config."""
    appmod = sys.modules[__name__]
    tenant_id = _require_authenticated_tenant_id(appmod)
    if not tenant_id:
        return jsonify(error="Unauthorized"), 401
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'ai_cs'):
        return modules.disabled_response('ai_cs')

    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        try:
            settings = CSAgentSettings.query.filter_by(tenant_id=tenant_id).first()
            if not settings:
                settings = CSAgentSettings(tenant_id=tenant_id)
                db.session.add(settings)

            if 'elevenlabs_agent_id' in data:
                settings.elevenlabs_agent_id = (data.get('elevenlabs_agent_id') or '').strip()
            if 'elevenlabs_api_key' in data:
                settings.elevenlabs_api_key = (data.get('elevenlabs_api_key') or '').strip()
            if 'admin_mobile_number' in data:
                settings.admin_mobile_number = (data.get('admin_mobile_number') or '').strip()
            if 'gemini_api_key' in data:
                settings.gemini_api_key = (data.get('gemini_api_key') or '').strip()
            if 'gemini_model' in data:
                settings.gemini_model = (data.get('gemini_model') or '').strip()
            db.session.commit()
            return jsonify(status='ok', settings=settings.to_dict()), 200
        except Exception as e:
            db.session.rollback()
            return jsonify(error=f"Database error: {str(e)}"), 500

    agent_id = ''
    admin_mobile_number = ''
    gemini_api_key_raw = ''
    gemini_model = ''
    elevenlabs_api_key_raw = ''
    tool_secret_created_at = None
    tool_secret_hint = ''
    try:
        settings = CSAgentSettings.query.filter_by(tenant_id=tenant_id).first()
        if settings:
            if settings.tool_secret_hash and settings.tool_secret_created_at:
                tool_secret_created_at = settings.tool_secret_created_at.isoformat()
                tool_secret_hint = settings.tool_secret_hint or ''
            agent_id = settings.elevenlabs_agent_id or ''
            elevenlabs_api_key_raw = settings.elevenlabs_api_key or ''
            admin_mobile_number = settings.admin_mobile_number or ''
            gemini_api_key_raw = settings.gemini_api_key or ''
            gemini_model = settings.gemini_model or ''
    except Exception:
        db.session.rollback()

    # DO NOT FALL BACK TO GLOBAL ELEVENLABS_AGENT_ID! Each tenant must have their own unique agent_id.

    return jsonify({
        'status': 'ok',
        'elevenlabs_agent_id': agent_id,
        'elevenlabs_api_key': _mask_secret_key(elevenlabs_api_key_raw),
        'admin_mobile_number': admin_mobile_number,
        # Masked -- never the raw key. Use has_gemini_key / has_elevenlabs_key to know one is set.
        'gemini_api_key': _mask_secret_key(gemini_api_key_raw),
        'gemini_model': gemini_model,
        'has_gemini_key': bool(gemini_api_key_raw),
        'has_elevenlabs_key': bool(elevenlabs_api_key_raw),
        'has_agent_id': bool(agent_id),
        # The tool secret itself is only ever returned by POST /api/cs-agent/tool-secret.
        'has_tool_secret': bool(tool_secret_created_at),
        'tool_secret_created_at': tool_secret_created_at,
        'tool_secret': tool_secret_hint,  # masked, like the other keys
        'tool_secret_header': cs_agent_tools.TOOL_SECRET_HEADER,
        'ws_url': f"wss://api.elevenlabs.io/v1/convai/conversation?agent_id={agent_id}" if agent_id else None
    }), 200


@app.route('/api/cs-agent/tool-secret', methods=['POST', 'DELETE'])
def cs_agent_tool_secret():
    """Admin-only: POST generates (or rotates) this tenant's ElevenLabs
    tool-webhook secret and returns it ONCE; DELETE revokes it. Rotating or
    revoking invalidates the previous secret immediately. Requires a real JWT
    -- a tool secret can never mint another one."""
    appmod = sys.modules[__name__]
    tenant_id = _require_authenticated_tenant_id(appmod)
    if not tenant_id:
        return jsonify(error="Unauthorized"), 401
    if 'admin' not in _jwt_roles():
        return jsonify(msg="Admins only!"), 403
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'ai_cs'):
        return modules.disabled_response('ai_cs')

    settings = CSAgentSettings.query.filter_by(tenant_id=tenant_id).first()
    if request.method == 'DELETE':
        if settings:
            settings.tool_secret_hash = None
            settings.tool_secret_created_at = None
            settings.tool_secret_hint = None
            db.session.commit()
        return jsonify(status='ok', has_tool_secret=False), 200

    if not settings:
        settings = CSAgentSettings(tenant_id=tenant_id)
        db.session.add(settings)
    secret = cs_agent_tools.generate_tool_secret(appmod, settings)
    db.session.commit()
    app.logger.info("CS agent tool secret generated for tenant %s", tenant_id)
    return jsonify({
        'status': 'ok',
        'secret': secret,
        'header_name': cs_agent_tools.TOOL_SECRET_HEADER,
        'header_value': secret,
        'masked': settings.tool_secret_hint,
        'created_at': settings.tool_secret_created_at.isoformat(),
    }), 200


@app.route('/api/cs-agent/tools/lookup-customer', methods=['GET', 'POST'])
def cs_tool_lookup_customer():
    appmod = sys.modules[__name__]
    tenant_id, is_jwt = cs_agent_tools.resolve_tenant_id(appmod)
    if not tenant_id:
        return jsonify(error="Unauthorized or tenant_id required"), 401
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'ai_cs'):
        return modules.disabled_response('ai_cs')
    
    phone = (
        request.args.get('phone') or 
        request.args.get('phone_number') or 
        request.args.get('caller_id') or 
        request.args.get('number')
    )
    if not phone and request.is_json:
        data = request.get_json(silent=True) or {}
        phone = (
            data.get('phone') or 
            data.get('phone_number') or 
            data.get('caller_id') or 
            data.get('number')
        )

    result = cs_agent_tools.lookup_customer(appmod, tenant_id, str(phone or '').strip())
    return jsonify(result), 200


@app.route('/api/cs-agent/tools/customer-status', methods=['GET', 'POST'])
@app.route('/api/cs-agent/tools/get-customer-status', methods=['GET', 'POST'])
def cs_tool_customer_status():
    appmod = sys.modules[__name__]
    tenant_id, is_jwt = cs_agent_tools.resolve_tenant_id(appmod)
    if not tenant_id:
        return jsonify(error="Unauthorized or tenant_id required"), 401
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'ai_cs'):
        return modules.disabled_response('ai_cs')

    customer_id = request.args.get('customer_id', type=int) or request.args.get('id', type=int)
    if not customer_id and request.is_json:
        data = request.get_json(silent=True) or {}
        raw_id = data.get('customer_id') or data.get('id')
        try:
            customer_id = int(raw_id) if raw_id is not None else None
        except (ValueError, TypeError):
            customer_id = None

    if not customer_id:
        return jsonify(error="customer_id is required"), 400

    result = cs_agent_tools.get_customer_status(appmod, tenant_id, customer_id)
    return jsonify(result), (200 if result.get('found') else 404)


@app.route('/api/cs-agent/tools/network-diagnostic', methods=['POST', 'GET'])
def cs_tool_network_diagnostic():
    appmod = sys.modules[__name__]
    tenant_id, is_jwt = cs_agent_tools.resolve_tenant_id(appmod)
    if not tenant_id:
        return jsonify(error="Unauthorized or tenant_id required"), 401
    _tenant = db.session.get(Tenant, tenant_id)
    if not modules.is_enabled(_tenant, 'ai_cs'):
        return modules.disabled_response('ai_cs')
    if not modules.is_enabled(_tenant, 'network'):
        return jsonify({"available": False, "message": "Network diagnostics are not available for this business. Offer to open a support ticket instead."}), 200

    data = (request.get_json(silent=True) or {}) if request.is_json else {}
    raw_id = data.get('customer_id') or request.args.get('customer_id') or request.args.get('id')
    if not raw_id:
        return jsonify(error="customer_id is required"), 400

    try:
        customer_id = int(raw_id)
    except (ValueError, TypeError):
        return jsonify(error="Invalid customer_id"), 400

    wait_seconds = data.get('wait_seconds') or request.args.get('wait_seconds', default=15)
    try:
        wait_seconds = int(wait_seconds)
    except (ValueError, TypeError):
        wait_seconds = 15

    result = cs_agent_tools.network_diagnostic(appmod, tenant_id, customer_id, wait_seconds=wait_seconds)
    return jsonify(result), 200


@app.route('/api/cs-agent/tools/send-payment-link', methods=['POST', 'GET'])
def cs_tool_send_payment_link():
    appmod = sys.modules[__name__]
    tenant_id, is_jwt = cs_agent_tools.resolve_tenant_id(appmod)
    if not tenant_id:
        return jsonify(error="Unauthorized or tenant_id required"), 401
    _tenant = db.session.get(Tenant, tenant_id)
    if not modules.is_enabled(_tenant, 'ai_cs'):
        return modules.disabled_response('ai_cs')
    if not modules.is_enabled(_tenant, 'whish_payments'):
        return jsonify({"available": False, "message": "Online payment links are not available for this business. Tell the customer how to pay at the office instead."}), 200

    data = (request.get_json(silent=True) or {}) if request.is_json else {}
    raw_id = data.get('customer_id') or request.args.get('customer_id') or request.args.get('id')
    if not raw_id:
        return jsonify(error="customer_id is required"), 400

    try:
        customer_id = int(raw_id)
    except (ValueError, TypeError):
        return jsonify(error="Invalid customer_id"), 400

    result = cs_agent_tools.send_payment_link(appmod, tenant_id, customer_id)
    return jsonify(result), 200


@app.route('/api/cs-agent/tools/escalate', methods=['POST', 'GET'])
@app.route('/api/cs-agent/tools/escalate-to-human', methods=['POST', 'GET'])
def cs_tool_escalate():
    appmod = sys.modules[__name__]
    tenant_id, is_jwt = cs_agent_tools.resolve_tenant_id(appmod)
    if not tenant_id:
        return jsonify(error="Unauthorized or tenant_id required"), 401
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'ai_cs'):
        return modules.disabled_response('ai_cs')

    data = (request.get_json(silent=True) or {}) if request.is_json else {}
    raw_id = data.get('customer_id') or request.args.get('customer_id') or request.args.get('id')
    customer_id = None
    if raw_id:
        try:
            customer_id = int(raw_id)
        except (ValueError, TypeError):
            pass

    reason = data.get('reason') or request.args.get('reason') or 'Customer requested assistance'
    summary = data.get('summary') or request.args.get('summary') or ''

    phone = (
        data.get('phone') or request.args.get('phone') or
        data.get('phone_number') or request.args.get('phone_number') or
        data.get('caller_id') or request.args.get('caller_id') or
        data.get('number') or request.args.get('number')
    )

    result = cs_agent_tools.escalate_to_human(appmod, tenant_id, customer_id, reason, summary, phone=phone)
    return jsonify(result), 200


@app.route('/api/cs-agent/recent-tickets', methods=['GET'])
def cs_get_recent_tickets():
    appmod = sys.modules[__name__]
    tenant_id = _require_authenticated_tenant_id(appmod)
    if not tenant_id:
        return jsonify(error="Unauthorized or tenant_id required"), 401
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'ai_cs'):
        return modules.disabled_response('ai_cs')

    limit = min(int(request.args.get('limit', 15)), 50)
    tickets = SupportTicket.query.filter_by(tenant_id=tenant_id).order_by(SupportTicket.id.desc()).limit(limit).all()
    logs = CSAgentMessageLog.query.filter_by(tenant_id=tenant_id).order_by(CSAgentMessageLog.id.desc()).limit(limit).all()

    return jsonify({
        "status": "ok",
        "tenant_id": tenant_id,
        "tickets": [{
            "id": t.id,
            "customer_id": t.customer_id,
            "title": t.title,
            "description": t.description,
            "status": t.status,
            "priority": t.priority,
            "created_at": t.created_at.strftime('%Y-%m-%d %H:%M:%S') if t.created_at else None,
        } for t in tickets],
        "message_logs": [{
            "id": l.id,
            "session_id": l.session_id,
            "direction": l.direction,
            "transcript": l.transcript,
            "tool_output": l.tool_output,
            "created_at": l.created_at.strftime('%Y-%m-%d %H:%M:%S') if l.created_at else None,
        } for l in logs]
    }), 200


def _require_authenticated_tenant_id(appmod):
    """Resolves tenant_id from a real JWT's claims only -- never from a
    query-string/body tenant_id or the tool-secret path that
    resolve_tenant_id() otherwise allows. Used by the memory CRUD and config
    endpoints below: unlike the tool-webhook endpoints (which legitimately
    need the secret-based path for server-to-server calls with no user
    session), these are admin-UI-only and read/write tenant-private data
    (Gemini system-prompt content, API keys), so they must require the same
    real authentication as any other admin page. Returns tenant_id, or None
    if there's no valid JWT (caller should then return 401)."""
    tenant_id, is_jwt = cs_agent_tools.resolve_tenant_id(appmod)
    if not is_jwt:
        try:
            verify_jwt_in_request()
        except Exception:
            return None
        claims = get_jwt()
        tenant_id = int(claims.get('tenant_id')) if claims and claims.get('tenant_id') else None
    return tenant_id


@app.route('/api/cs-agent/memory', methods=['GET', 'POST'])
def cs_agent_memory():
    appmod = sys.modules[__name__]
    tenant_id = _require_authenticated_tenant_id(appmod)
    if not tenant_id:
        return jsonify(error="Unauthorized"), 401
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'ai_cs'):
        return modules.disabled_response('ai_cs')

    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        question_text = (data.get('question_text') or '').strip()
        answer_text = (data.get('answer_text') or '').strip()
        if not question_text or not answer_text:
            return jsonify(error="question_text and answer_text are required"), 400

        created_by_id = None
        try:
            verify_jwt_in_request(optional=True)
            current_username = get_jwt_identity()
            if current_username:
                current_user = User.query.filter_by(username=current_username).first()
                if current_user:
                    created_by_id = current_user.id
        except Exception:
            pass

        source = data.get('source') or 'manual'
        source_log_id = data.get('source_log_id')
        entry = cs_agent_tools.add_knowledge_entry(
            appmod, tenant_id, question_text, answer_text,
            source=source, source_log_id=source_log_id, created_by_id=created_by_id
        )
        return jsonify(status='ok', entry=entry.to_dict()), 200

    entries = cs_agent_tools.list_knowledge_entries(appmod, tenant_id)
    return jsonify(status='ok', entries=[e.to_dict() for e in entries]), 200


@app.route('/api/cs-agent/memory/recent-logs', methods=['GET'])
def cs_agent_memory_recent_logs():
    appmod = sys.modules[__name__]
    tenant_id = _require_authenticated_tenant_id(appmod)
    if not tenant_id:
        return jsonify(error="Unauthorized"), 401
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'ai_cs'):
        return modules.disabled_response('ai_cs')

    limit = min(int(request.args.get('limit', 50)), 100)
    logs = CSAgentMessageLog.query.filter_by(tenant_id=tenant_id).order_by(
        CSAgentMessageLog.id.desc()
    ).limit(limit).all()
    return jsonify(status='ok', logs=[l.to_dict() for l in logs]), 200


@app.route('/api/cs-agent/memory/<int:entry_id>', methods=['PUT'])
def cs_agent_memory_update(entry_id):
    appmod = sys.modules[__name__]
    tenant_id = _require_authenticated_tenant_id(appmod)
    if not tenant_id:
        return jsonify(error="Unauthorized"), 401
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'ai_cs'):
        return modules.disabled_response('ai_cs')

    data = request.get_json(silent=True) or {}
    if 'is_active' not in data:
        return jsonify(error="is_active is required"), 400

    ok = cs_agent_tools.set_knowledge_entry_active(appmod, tenant_id, entry_id, bool(data['is_active']))
    if not ok:
        return jsonify(error="Entry not found"), 404
    return jsonify(status='ok'), 200


@app.route('/api/cs-agent/memory/<int:entry_id>', methods=['DELETE'])
def cs_agent_memory_delete(entry_id):
    appmod = sys.modules[__name__]
    tenant_id = _require_authenticated_tenant_id(appmod)
    if not tenant_id:
        return jsonify(error="Unauthorized"), 401
    if not modules.is_enabled(db.session.get(Tenant, tenant_id), 'ai_cs'):
        return modules.disabled_response('ai_cs')

    ok = cs_agent_tools.delete_knowledge_entry(appmod, tenant_id, entry_id)
    if not ok:
        return jsonify(error="Entry not found"), 404
    return jsonify(status='ok'), 200


@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve(path):
    # Unknown API paths must 404 (as JSON), never fall back to the SPA HTML.
    if path.startswith('api/'):
        return jsonify(msg="Not found"), 404
    if path != "" and os.path.exists(os.path.join(app.static_folder, path)):
        response = send_from_directory(app.static_folder, path)
        if path in ['service-worker.js', 'manifest.json', 'index.html']:
            response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
            response.headers['Pragma'] = 'no-cache'
            response.headers['Expires'] = '0'
        elif path.startswith('static/'):
            # CRA puts its content-hashed build assets under static/.
            response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
        return response
    elif path.startswith('uploads/'):
        return send_from_directory('.', path)
    else:
        response = send_from_directory(app.static_folder, 'index.html')
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
        return response

# Start the Flask app
if __name__ == '__main__':
    app.run(host='0.0.0.0',debug=False)

