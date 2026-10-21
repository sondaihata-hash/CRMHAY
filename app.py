from functools import wraps
import importlib.util
import pkgutil
import secrets
import werkzeug
from flask import Flask, g, render_template, request, redirect, url_for, flash, Response, send_file, session
from flask_sqlalchemy import SQLAlchemy
from datetime import datetime, timedelta
from sqlalchemy import text, inspect, func
from sqlalchemy.orm import selectinload
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.security import check_password_hash, generate_password_hash

if not hasattr(pkgutil, 'get_loader'):
    def _compat_get_loader(module_name):
        if module_name == '__main__':
            return None
        try:
            spec = importlib.util.find_spec(module_name)
        except (ImportError, ValueError, AttributeError):
            return None
        if spec is None:
            return None
        return spec.loader
    pkgutil.get_loader = _compat_get_loader

if not hasattr(werkzeug, '__version__'):
    werkzeug.__version__ = '3.0.0'
try:
    from celery import Celery
except ImportError:  # Allows local development before optional worker deps install.
    Celery = None
import ast
import csv
import io
import json
import hashlib
import logging
import math
import os
import re
import tempfile
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
import time
import threading
import uuid

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INSTANCE_DIR = os.path.join(BASE_DIR, 'instance')
os.makedirs(INSTANCE_DIR, exist_ok=True)
DB_PATH = os.path.join(INSTANCE_DIR, 'crm.db')
# The database is the source of truth. This JSON file is a recovery copy
# written after each successful Facebook sync.
CUSTOMER_SNAPSHOT_PATH = os.environ.get(
    'CUSTOMER_SNAPSHOT_PATH', os.path.join(INSTANCE_DIR, 'customers-backup.json')
)
DATABASE_URL = os.environ.get('DATABASE_URL')
if DATABASE_URL and DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)

app = Flask(__name__)
app.config['SQLALCHEMY_DATABASE_URI'] = DATABASE_URL or f'sqlite:///{DB_PATH}'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
secret_key = os.environ.get('CRM_SECRET_KEY')
is_production = os.environ.get('KOYEB', '').lower() == 'true' or os.environ.get('RENDER', '').lower() == 'true' or os.environ.get('FLASK_ENV') == 'production'
if not secret_key and is_production:
    raise RuntimeError('CRM_SECRET_KEY must be configured in production.')
app.config['SECRET_KEY'] = secret_key or 'dev-secret'
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=is_production,
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)

MOBILE_CORS_ORIGINS = {
    'capacitor://localhost',
    'http://localhost',
    'https://localhost',
    'https://crmhay.cloud',
}


@app.after_request
def add_mobile_cors_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
    response.headers.setdefault('Cross-Origin-Resource-Policy', 'same-origin')
    if is_production:
        response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
    origin = request.headers.get('Origin')
    if origin in MOBILE_CORS_ORIGINS:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, OPTIONS'
        response.headers['Access-Control-Max-Age'] = '600'
        response.headers.add('Vary', 'Origin')
    return response

db = SQLAlchemy(app)

# Configure these in Render for durable background jobs.  When absent, the
# local-thread fallback keeps development/demo deployments usable.
CELERY_BROKER_URL = os.environ.get('REDIS_URL') or os.environ.get('CELERY_BROKER_URL')
celery = None
if CELERY_BROKER_URL and Celery:
    celery = Celery(app.import_name, broker=CELERY_BROKER_URL, backend=CELERY_BROKER_URL)
    celery.conf.update(task_track_started=True, task_acks_late=True, worker_prefetch_multiplier=1)

logger = logging.getLogger(__name__)

ADMIN_ENDPOINTS = {
    'settings', 'add_setting', 'edit_setting', 'sales_groups',
    'add_sales_group', 'delete_sales_group', 'update_sales_group_link',
    'sync_facebook_customers', 'sync_facebook_status', 'facebook_export',
    'delete_customer', 'users', 'add_user', 'toggle_user', 'assign_customer',
    'facebook_import_legacy', 'reminders', 'complete_reminder', 'audit_logs',
    'save_commission_sheet', 'sync_commission_sheet', 'map_commission_employee',
    'override_order_commission',
}

# Background sync state — single-worker safe
# ponytail: upgrade to Redis/Celery when moving to multi-worker
_sync_state = {
    'running': False,
    'result': None,
    'message': '',
    'imported': 0,
    'updated': 0,
    'started_at': None,
    'finished_at': None,
}
_sync_lock = threading.Lock()

# Bounded high-water marks: enough for a full historical import while still
# preventing a broken Facebook pagination cursor from running forever.
MAX_API_CALLS_PER_SYNC = 10000
MAX_CONVERSATION_PAGES = 1000
MAX_PAGE_PAGINATION_ROUNDS = 20
FACEBOOK_API_TIMEOUT = 15  # seconds per HTTP request
API_RATE_DELAY = 0.25  # seconds between Facebook API calls
DEFAULT_SYNC_CONVERSATION_LIMIT = 5000
MAX_SYNC_CONVERSATION_LIMIT = 10000
CONVERSATIONS_PER_REQUEST = 25
DEFAULT_HOTLINE_NUMBERS = frozenset({
    '0707866676',
    '0794753133',
    '0918374251',
    '0918374257',
    '0978587075',
})


class Organization(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    slug = db.Column(db.String(120), unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


def default_organization_id():
    """Return the compatibility organization used by single-tenant installs."""
    try:
        return db.session.query(Organization.id).filter_by(slug='default').scalar()
    except SQLAlchemyError:
        return None


def active_organization_id():
    user = current_user()
    return (
        user.organization_id if user and user.organization_id
        else getattr(g, 'organization_id', None) or default_organization_id()
    )


class Customer(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True, default=default_organization_id)
    name = db.Column(db.String(200), nullable=False)
    first_name = db.Column(db.String(100), nullable=True)
    last_name = db.Column(db.String(100), nullable=True)
    facebook_id = db.Column(db.String(100), nullable=True)
    conversation_id = db.Column(db.String(200), nullable=True)
    profile_pic = db.Column(db.Text, nullable=True)
    gender = db.Column(db.String(20), nullable=True)
    locale = db.Column(db.String(20), nullable=True)
    email = db.Column(db.String(200), nullable=True)
    phone = db.Column(db.String(50), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    page_name = db.Column(db.String(200), nullable=True)
    location = db.Column(db.String(200), nullable=True)
    last_message_date = db.Column(db.DateTime, nullable=True)
    message_excerpt = db.Column(db.Text, nullable=True)
    source = db.Column(db.String(50), default='manual')
    message_count = db.Column(db.Integer, default=0)
    tags = db.Column(db.String(500), nullable=True)
    points = db.Column(db.Integer, nullable=False, default=0)
    assigned_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True, default=default_organization_id)
    username = db.Column(db.String(120), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='sales')
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_login_at = db.Column(db.DateTime, nullable=True)
    customers = db.relationship('Customer', backref='assigned_user', lazy=True)


class Setting(db.Model):
    __table_args__ = (
        db.UniqueConstraint('organization_id', 'key', name='uq_setting_organization_key'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True, default=default_organization_id)
    key = db.Column(db.String(200), nullable=False)
    value = db.Column(db.Text, nullable=True)
    description = db.Column(db.String(400), nullable=True)


class SyncJob(db.Model):
    id = db.Column(db.String(36), primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True, default=default_organization_id)
    status = db.Column(db.String(20), nullable=False, default='queued', index=True)
    message = db.Column(db.Text, nullable=True)
    imported = db.Column(db.Integer, nullable=False, default=0)
    updated = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    started_at = db.Column(db.DateTime, nullable=True)
    finished_at = db.Column(db.DateTime, nullable=True)


class Order(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True, default=default_organization_id)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False, index=True)
    code = db.Column(db.String(40), nullable=False, unique=True)
    total_amount = db.Column(db.Float, nullable=False, default=0)
    status = db.Column(db.String(30), nullable=False, default='Mới')
    note = db.Column(db.Text, nullable=True)
    delivery_address = db.Column(db.String(400), nullable=True)
    discount_amount = db.Column(db.Float, nullable=False, default=0)
    vat_amount = db.Column(db.Float, nullable=False, default=0)
    payment_details = db.Column(db.String(400), nullable=True)
    paid_amount = db.Column(db.Float, nullable=False, default=0)
    sales_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True, index=True)
    commission_override = db.Column(db.Float, nullable=True)
    commission_override_reason = db.Column(db.String(400), nullable=True)
    commission_override_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    commission_override_at = db.Column(db.DateTime, nullable=True)
    points_awarded = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    customer = db.relationship('Customer', backref=db.backref('orders', lazy=True))
    sales_user = db.relationship('User', foreign_keys=[sales_user_id])
    commission_override_user = db.relationship('User', foreign_keys=[commission_override_by])


class OrderItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), nullable=False, index=True)
    product_code = db.Column(db.String(100), nullable=True)
    product_name = db.Column(db.String(300), nullable=False)
    unit = db.Column(db.String(50), nullable=True)
    quantity = db.Column(db.Float, nullable=False, default=1)
    unit_price = db.Column(db.Float, nullable=False, default=0)
    cost_price_snapshot = db.Column(db.Float, nullable=True)
    order = db.relationship('Order', backref=db.backref('items', lazy=True, cascade='all, delete-orphan'))


class SalesCostMapping(db.Model):
    __table_args__ = (
        db.UniqueConstraint('organization_id', 'employee_code', name='uq_sales_cost_mapping_employee'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True)
    employee_code = db.Column(db.String(120), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    user = db.relationship('User')


class SalesProductCost(db.Model):
    __table_args__ = (
        db.UniqueConstraint(
            'organization_id', 'employee_code', 'product_code', 'unit',
            name='uq_sales_product_cost_employee_product_unit',
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True)
    employee_code = db.Column(db.String(120), nullable=False, index=True)
    product_code = db.Column(db.String(100), nullable=False)
    unit = db.Column(db.String(50), nullable=False)
    cost_price = db.Column(db.Float, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class SalesGroup(db.Model):
    """A manually maintained destination list for the user's Zalo groups."""
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True, default=default_organization_id)
    name = db.Column(db.String(200), nullable=False, unique=True)
    description = db.Column(db.String(400), nullable=True)
    zalo_url = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class SalesHandoff(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True, default=default_organization_id)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False, index=True)
    group_id = db.Column(db.Integer, db.ForeignKey('sales_group.id'), nullable=False, index=True)
    message = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    customer = db.relationship(
        'Customer',
        backref=db.backref('sales_handoffs', lazy=True, cascade='all, delete-orphan'),
    )
    group = db.relationship('SalesGroup', backref=db.backref('handoffs', lazy=True))


class MessageLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True, default=default_organization_id)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False, index=True)
    sender_type = db.Column(db.String(30), nullable=False, default='customer')
    channel = db.Column(db.String(30), nullable=False, default='zalo')
    message = db.Column(db.Text, nullable=False)
    external_message_id = db.Column(db.String(200), nullable=True)
    sent_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    customer = db.relationship('Customer', backref=db.backref('message_logs', lazy=True, cascade='all, delete-orphan'))


class Reminder(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True, default=default_organization_id)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False, index=True)
    assigned_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True, index=True)
    title = db.Column(db.String(200), nullable=False)
    note = db.Column(db.Text, nullable=True)
    due_at = db.Column(db.DateTime, nullable=True)
    priority = db.Column(db.String(20), nullable=False, default='medium')
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime, nullable=True)
    customer = db.relationship('Customer', backref=db.backref('reminders', lazy=True, cascade='all, delete-orphan'))
    assigned_user = db.relationship('User', backref=db.backref('reminders', lazy=True))


class AuditLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organization.id'), nullable=True, index=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True, index=True)
    action = db.Column(db.String(80), nullable=False, index=True)
    resource_type = db.Column(db.String(80), nullable=False)
    resource_id = db.Column(db.String(80), nullable=True)
    details = db.Column(db.Text, nullable=True)
    ip_address = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)


class LoginThrottle(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    throttle_key = db.Column(db.String(128), nullable=False, unique=True, index=True)
    username = db.Column(db.String(120), nullable=False, index=True)
    ip_address = db.Column(db.String(64), nullable=True)
    failed_attempts = db.Column(db.Integer, nullable=False, default=0)
    first_failed_at = db.Column(db.DateTime, nullable=True)
    locked_until = db.Column(db.DateTime, nullable=True, index=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


def write_customer_snapshot():
    """Atomically save customer data, retaining the last known-good snapshot."""
    customers = Customer.query.order_by(Customer.id).all()
    fields = (
        'id', 'organization_id', 'name', 'first_name', 'last_name', 'facebook_id',
        'conversation_id', 'profile_pic', 'gender', 'locale', 'email', 'phone',
        'notes', 'page_name', 'location', 'message_excerpt', 'source',
        'message_count', 'tags', 'created_at', 'last_message_date',
    )
    payload = {
        'schema_version': 2,
        'generated_at': datetime.utcnow().isoformat() + 'Z',
        'customer_count': len(customers),
        'customers': [{
            field: (getattr(customer, field).isoformat() if isinstance(
                getattr(customer, field), datetime) else getattr(customer, field)
            ) for field in fields
        } for customer in customers],
    }
    snapshot_dir = os.path.dirname(os.path.abspath(CUSTOMER_SNAPSHOT_PATH))
    os.makedirs(snapshot_dir, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(prefix='.customers-', suffix='.json', dir=snapshot_dir)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as snapshot_file:
            json.dump(payload, snapshot_file, ensure_ascii=False, indent=2)
            snapshot_file.flush()
            os.fsync(snapshot_file.fileno())
        try:
            os.chmod(temporary_path, 0o600)
        except OSError:
            pass
        previous_path = CUSTOMER_SNAPSHOT_PATH + '.previous'
        if os.path.exists(CUSTOMER_SNAPSHOT_PATH):
            os.replace(CUSTOMER_SNAPSHOT_PATH, previous_path)
        os.replace(temporary_path, CUSTOMER_SNAPSHOT_PATH)
        try:
            os.chmod(CUSTOMER_SNAPSHOT_PATH, 0o600)
            if os.path.exists(previous_path):
                os.chmod(previous_path, 0o600)
        except OSError:
            pass
        logger.info('Customer snapshot saved: %s (%d customers)', CUSTOMER_SNAPSHOT_PATH, len(customers))
    except Exception:
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass
        raise


def record_audit(action, resource_type, resource_id=None, details=None, organization_id=None):
    """Queue a non-sensitive audit event in the same transaction as a mutation."""
    try:
        ip_address = (request.remote_addr or '')[:64]
    except RuntimeError:
        ip_address = None
    db.session.add(AuditLog(
        organization_id=organization_id if organization_id is not None else active_organization_id(),
        actor_user_id=current_user().id if current_user() else None,
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id) if resource_id is not None else None,
        details=json.dumps(details or {}, ensure_ascii=False, default=str),
        ip_address=ip_address,
    ))


def login_throttle_key(username, ip_address):
    return hashlib.sha256(
        f'{username.lower()}|{ip_address or "unknown"}'.encode('utf-8')
    ).hexdigest()


def login_limits():
    try:
        max_attempts = max(3, min(int(os.environ.get('CRM_LOGIN_MAX_ATTEMPTS', '5')), 20))
    except ValueError:
        max_attempts = 5
    try:
        lock_minutes = max(1, min(int(os.environ.get('CRM_LOGIN_LOCK_MINUTES', '15')), 1440))
    except ValueError:
        lock_minutes = 15
    return max_attempts, lock_minutes


def login_is_locked(username, ip_address, now=None):
    throttle = LoginThrottle.query.filter_by(
        throttle_key=login_throttle_key(username, ip_address)
    ).first()
    now = now or datetime.utcnow()
    return throttle if throttle and throttle.locked_until and throttle.locked_until > now else None


def record_failed_login(username, ip_address):
    now = datetime.utcnow()
    key = login_throttle_key(username, ip_address)
    throttle = LoginThrottle.query.filter_by(throttle_key=key).first()
    if not throttle:
        throttle = LoginThrottle(
            throttle_key=key, username=username[:120], ip_address=(ip_address or '')[:64],
            failed_attempts=0, first_failed_at=now,
        )
        db.session.add(throttle)
    throttle.failed_attempts = (throttle.failed_attempts or 0) + 1
    throttle.updated_at = now
    max_attempts, lock_minutes = login_limits()
    if throttle.failed_attempts >= max_attempts:
        throttle.locked_until = now + timedelta(minutes=lock_minutes)
    db.session.commit()
    return throttle


def clear_failed_logins(username, ip_address):
    key = login_throttle_key(username, ip_address)
    throttle = LoginThrottle.query.filter_by(throttle_key=key).first()
    if throttle:
        db.session.delete(throttle)
        db.session.commit()


def ensure_organization_columns():
    """Add tenant columns and assign all pre-tenant rows to the default org."""
    default_org = Organization.query.filter_by(slug='default').first()
    if not default_org:
        default_org = Organization(
            name=os.environ.get('CRM_ORGANIZATION_NAME', 'CRM HAY'),
            slug='default',
        )
        db.session.add(default_org)
        db.session.flush()
    tables = set(inspect(db.engine).get_table_names())
    tenant_tables = (
        'user', 'customer', 'order', 'reminder', 'setting', 'sync_job',
        'sales_group', 'sales_handoff', 'message_log',
    )
    for table in tenant_tables:
        if table not in tables:
            continue
        columns = {column['name'] for column in inspect(db.engine).get_columns(table)}
        if 'organization_id' not in columns:
            quoted = f'"{table}"'
            db.session.execute(text(
                f'ALTER TABLE {quoted} ADD COLUMN organization_id INTEGER'
            ))
        db.session.execute(text(
            f'UPDATE "{table}" SET organization_id = :organization_id '
            'WHERE organization_id IS NULL'
        ), {'organization_id': default_org.id})
        db.session.execute(text(
            f'CREATE INDEX IF NOT EXISTS "ix_{table}_organization_id" '
            f'ON "{table}" (organization_id)'
        ))
    db.session.commit()
    ensure_setting_tenant_constraint()


def ensure_setting_tenant_constraint():
    """Replace the legacy global Setting.key uniqueness with per-tenant uniqueness."""
    if db.engine.dialect.name == 'sqlite':
        definition = db.session.execute(text(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='setting'"
        )).scalar() or ''
        has_global_unique = bool(
            re.search(r'UNIQUE\s*\(\s*["`]?key["`]?\s*\)', definition, re.IGNORECASE)
            or re.search(r'\bkey\b[^,]*\bUNIQUE\b', definition, re.IGNORECASE)
        )
        if has_global_unique:
            db.session.execute(text('ALTER TABLE setting RENAME TO setting_legacy'))
            db.session.execute(text(
                'CREATE TABLE setting ('
                'id INTEGER NOT NULL, organization_id INTEGER, key VARCHAR(200) NOT NULL, '
                'value TEXT, description VARCHAR(400), PRIMARY KEY (id), '
                'FOREIGN KEY(organization_id) REFERENCES organization (id), '
                'UNIQUE (organization_id, key))'
            ))
            db.session.execute(text(
                'INSERT INTO setting (id, organization_id, key, value, description) '
                'SELECT id, organization_id, key, value, description FROM setting_legacy'
            ))
            db.session.execute(text('DROP TABLE setting_legacy'))
            db.session.commit()
        return

    inspector = inspect(db.engine)
    for constraint in inspector.get_unique_constraints('setting'):
        if constraint.get('column_names') == ['key'] and constraint.get('name'):
            db.session.execute(text(
                f'ALTER TABLE "setting" DROP CONSTRAINT "{constraint["name"]}"'
            ))
    db.session.execute(text(
        'CREATE UNIQUE INDEX IF NOT EXISTS uq_setting_organization_key '
        'ON "setting" (organization_id, key)'
    ))
    db.session.commit()


def ensure_customer_columns():
    columns = {column['name'] for column in inspect(db.engine).get_columns('customer')}
    new_columns = {
        'page_name': 'TEXT',
        'location': 'TEXT',
        'last_message_date': 'DATETIME',
        'message_excerpt': 'TEXT',
        'source': 'TEXT',
        'first_name': 'TEXT',
        'last_name': 'TEXT',
        'conversation_id': 'TEXT',
        'profile_pic': 'TEXT',
        'gender': 'TEXT',
        'locale': 'TEXT',
        'message_count': 'INTEGER DEFAULT 0',
        'tags': 'TEXT',
        'points': 'INTEGER DEFAULT 0',
        'assigned_user_id': 'INTEGER',
    }
    for column_name, column_type in new_columns.items():
        if column_name not in columns:
            db.session.execute(text(f'ALTER TABLE customer ADD COLUMN {column_name} {column_type}'))
    db.session.commit()


def current_user():
    try:
        user_id = session.get('user_id')
    except RuntimeError:
        return None
    return db.session.get(User, user_id) if user_id else None


@app.context_processor
def inject_current_user():
    return {'current_user': current_user, 'csrf_token': csrf_token}


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        user = current_user()
        if not user or not user.is_active:
            session.clear()
            return redirect(url_for('login', next=request.full_path))
        return view(*args, **kwargs)
    return wrapped_view


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped_view(*args, **kwargs):
        if current_user().role != 'admin':
            return 'Bạn không có quyền thực hiện thao tác này.', 403
        return view(*args, **kwargs)
    return wrapped_view


def visible_customer_query():
    user = current_user()
    query = Customer.query.filter(Customer.organization_id == active_organization_id())
    if user.role != 'admin':
        query = query.filter(Customer.assigned_user_id == user.id)
    return query


def visible_user_query():
    return User.query.filter(User.organization_id == active_organization_id())


def get_visible_customer(customer_id):
    return visible_customer_query().filter(Customer.id == customer_id).first_or_404()


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip().lower()
        password = request.form.get('password') or ''
        ip_address = request.remote_addr or 'unknown'
        locked = login_is_locked(username, ip_address)
        if locked:
            retry_at = locked.locked_until.strftime('%H:%M')
            flash(f'Đăng nhập tạm khóa do thử sai quá nhiều lần. Vui lòng thử lại sau {retry_at}.', 'danger')
            return render_template('login.html'), 429
        user = User.query.filter_by(username=username, is_active=True).first()
        if not user or not check_password_hash(user.password_hash, password):
            throttle = record_failed_login(username, ip_address)
            max_attempts, _ = login_limits()
            remaining = max(0, max_attempts - throttle.failed_attempts)
            if throttle.locked_until:
                message = 'Đăng nhập tạm khóa do thử sai quá nhiều lần. Vui lòng thử lại sau ít phút.'
                status = 429
            else:
                message = f'Tên đăng nhập hoặc mật khẩu không đúng. Bạn còn {remaining} lần thử.'
                status = 401
            flash(message, 'danger')
            return render_template('login.html'), status
        clear_failed_logins(username, ip_address)
        session.clear()
        session['user_id'] = user.id
        user.last_login_at = datetime.utcnow()
        record_audit('login.success', 'User', user.id, {'username': user.username}, user.organization_id)
        db.session.commit()
        next_url = request.args.get('next') or url_for('index')
        parsed_next = urlsplit(next_url)
        if (
            not next_url.startswith('/') or next_url.startswith('//')
            or parsed_next.scheme or parsed_next.netloc or '\\' in next_url
            or any(ord(character) < 32 for character in next_url)
        ):
            next_url = url_for('index')
        return redirect(next_url)
    return render_template('login.html')


@app.route('/logout', methods=['POST'])
@login_required
def logout():
    session.clear()
    return redirect(url_for('login'))


@app.route('/account/password', methods=['GET', 'POST'])
@login_required
def change_password():
    user = current_user()
    if request.method == 'POST':
        current_password = request.form.get('current_password') or ''
        new_password = request.form.get('new_password') or ''
        confirmation = request.form.get('confirmation') or ''
        if not check_password_hash(user.password_hash, current_password):
            flash('Mật khẩu hiện tại không đúng.', 'danger')
        elif len(new_password) < 12:
            flash('Mật khẩu mới phải có ít nhất 12 ký tự.', 'danger')
        elif new_password != confirmation:
            flash('Xác nhận mật khẩu mới không khớp.', 'danger')
        else:
            user.password_hash = generate_password_hash(new_password)
            record_audit('user.password_change', 'User', user.id)
            db.session.commit()
            flash('Đã đổi mật khẩu thành công.', 'success')
            return redirect(url_for('index'))
    return render_template('change_password.html')


@app.route('/admin/audit-log')
@admin_required
def audit_logs():
    page = max(request.args.get('page', 1, type=int), 1)
    page_size = 50
    query = AuditLog.query.filter_by(
        organization_id=active_organization_id(),
    ).order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    pagination = query.paginate(page=page, per_page=page_size, error_out=False)
    return render_template('audit_log.html', logs=pagination.items, pagination=pagination)


@app.route('/admin/users')
@admin_required
def users():
    return render_template('users.html', users=visible_user_query().order_by(User.role, User.username).all())


@app.route('/admin/users/add', methods=['POST'])
@admin_required
def add_user():
    username = (request.form.get('username') or '').strip().lower()
    password = request.form.get('password') or ''
    if not username or len(password) < 8:
        flash('Tên đăng nhập và mật khẩu tối thiểu 8 ký tự là bắt buộc.', 'danger')
    elif User.query.filter_by(username=username).first():
        flash('Tên đăng nhập đã tồn tại.', 'warning')
    else:
        user = User(
            username=username, password_hash=generate_password_hash(password), role='sales',
            organization_id=active_organization_id(),
        )
        db.session.add(user)
        db.session.flush()
        record_audit('user.create', 'User', user.id, {'role': user.role})
        db.session.commit()
        flash('Đã tạo tài khoản Sales.', 'success')
    return redirect(url_for('users'))


@app.route('/admin/users/<int:user_id>/toggle', methods=['POST'])
@admin_required
def toggle_user(user_id):
    user = visible_user_query().filter(User.id == user_id).first_or_404()
    if user.role == 'admin':
        flash('Không thể khóa tài khoản Admin từ màn hình này.', 'warning')
    else:
        user.is_active = not user.is_active
        record_audit('user.status_change', 'User', user.id, {'is_active': user.is_active})
        db.session.commit()
        flash(f"Đã {'mở khóa' if user.is_active else 'khóa'} tài khoản Sales.", 'success')
    return redirect(url_for('users'))


@app.route('/customers/<int:c_id>/assign', methods=['POST'])
@admin_required
def assign_customer(c_id):
    customer = get_visible_customer(c_id)
    user_id = request.form.get('assigned_user_id', type=int)
    user = visible_user_query().filter(User.id == user_id).first() if user_id else None
    if user_id and (not user or user.role != 'sales' or not user.is_active):
        flash('Sales được chọn không hợp lệ hoặc đã bị khóa.', 'danger')
    else:
        customer.assigned_user_id = user.id if user else None
        record_audit('customer.assign', 'Customer', customer.id, {'assigned_user_id': user.id if user else None})
        db.session.commit()
        flash('Đã cập nhật Sales phụ trách.', 'success')
    return redirect(url_for('customer_detail', c_id=customer.id))


def ensure_sales_group_columns():
    columns = {column['name'] for column in inspect(db.engine).get_columns('sales_group')}
    if 'zalo_url' not in columns:
        db.session.execute(text('ALTER TABLE sales_group ADD COLUMN zalo_url TEXT'))
        db.session.commit()


def ensure_user_columns():
    columns = {column['name'] for column in inspect(db.engine).get_columns('user')}
    new_columns = {'role': "TEXT DEFAULT 'sales'", 'is_active': 'BOOLEAN DEFAULT 1', 'last_login_at': 'DATETIME'}
    for column_name, column_type in new_columns.items():
        if column_name not in columns:
            db.session.execute(text(f'ALTER TABLE "user" ADD COLUMN {column_name} {column_type}'))
    db.session.commit()


def csrf_token():
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token


def validate_csrf_token():
    submitted = request.form.get('_csrf_token') or request.headers.get('X-CSRF-Token')
    expected = session.get('_csrf_token')
    if not expected or not submitted or not secrets.compare_digest(submitted, expected):
        return 'CSRF token không hợp lệ.', 400
    return None


@app.before_request
def require_authentication():
    if (
        request.endpoint in {'login', 'index', 'static', 'healthz', 'readyz'}
        or (request.endpoint or '').startswith('api_')
    ):
        return None
    user = current_user()
    if not user or not user.is_active:
        session.clear()
        return redirect(url_for('login', next=request.full_path))
    if request.endpoint in ADMIN_ENDPOINTS and user.role != 'admin':
        return 'Bạn không có quyền thực hiện thao tác này.', 403
    if request.method == 'POST':
        return validate_csrf_token()
    return None


@app.route('/healthz')
def healthz():
    """Cheap liveness probe that does not require database access."""
    return {'status': 'ok'}


@app.route('/readyz')
def readyz():
    """Readiness probe used by the load balancer and deployment checks."""
    try:
        db.session.execute(text('SELECT 1'))
        tables = set(inspect(db.engine).get_table_names())
        required = {'organization', 'user', 'customer', 'order', 'reminder', 'setting'}
        if not required.issubset(tables):
            raise RuntimeError('database migrations are incomplete')
        return {'status': 'ready'}, 200
    except Exception:
        db.session.rollback()
        logger.exception('Readiness check failed')
        return {'status': 'not_ready'}, 503


def extract_phone_numbers(text_value):
    if not text_value:
        return []

    patterns = [
        r'(?<!\d)(?:\+?84\d{9,10}|0\d{9,10})(?!\d)',
        r'(?<!\d)\+?84[\s.-]?\d{3}[\s.-]?\d{3}[\s.-]?\d{3}(?!\d)',
        r'(?<!\d)\+?84[\s.-]?\d{2}[\s.-]?\d{4}[\s.-]?\d{4}(?!\d)',
        r'(?<!\d)0\d{3}[\s.-]?\d{3}[\s.-]?\d{3,4}(?!\d)',
    ]

    found = []
    for pattern in patterns:
        for match in re.finditer(pattern, text_value):
            found.append(match.group(0))

    normalized = []
    for value in found:
        cleaned = re.sub(r'[\s.-]', '', value)
        if cleaned.startswith('+84'):
            cleaned = '0' + cleaned[3:]
        elif cleaned.startswith('84') and len(cleaned) in {11, 12}:
            cleaned = '0' + cleaned[2:]
        if 10 <= len(cleaned) <= 12 and cleaned not in normalized:
            normalized.append(cleaned)

    return normalized


def configured_hotline_numbers():
    configured = os.environ.get('CRM_HOTLINE_NUMBERS', '')
    return DEFAULT_HOTLINE_NUMBERS | {
        number
        for value in configured.split(',')
        for number in extract_phone_numbers(value.strip())
    }


def is_configured_hotline_number(phone):
    """Return whether a stored or submitted phone value is one of our hotlines."""
    if not phone:
        return False
    return any(number in configured_hotline_numbers()
               for number in extract_phone_numbers(str(phone)))


def sanitize_customer_phone(phone):
    """Never persist a company hotline as a customer's phone number."""
    return '' if is_configured_hotline_number(phone) else phone


def clear_configured_hotlines_from_customers():
    """Remove stale company hotline values saved before the phone filter existed."""
    affected = 0
    for customer in Customer.query.filter(
        Customer.phone.isnot(None), Customer.phone != ''
    ).all():
        if is_configured_hotline_number(customer.phone):
            customer.phone = ''
            affected += 1
    if affected:
        db.session.commit()
        logger.info('Cleared configured hotline from %d customer record(s)', affected)
    return affected


def extract_customer_phone_numbers(messages, page_id):
    customer_texts = [
        msg.get('message') or msg.get('story') or ''
        for msg in messages
        if (msg.get('from') or {}).get('id') and (msg.get('from') or {}).get('id') != page_id
    ]
    hotline_numbers = configured_hotline_numbers()
    return [
        number
        for text_value in customer_texts
        for number in extract_phone_numbers(text_value)
        if number not in hotline_numbers
    ]


def normalize_location_name(location):
    if not isinstance(location, str):
        return ''
    normalized = location.strip().title()
    if re.fullmatch(r'tp\.?\s*hcm', location.strip(), re.IGNORECASE):
        return 'Hồ Chí Minh'
    return normalized.replace('Thành Phố', 'Thành phố')


def extract_location(text_value):
    if not text_value:
        return ''
    text = re.sub(r'[ \t]+', ' ', text_value).strip()
    location_prefix = re.compile(
        r'(?:địa\s+chỉ\s+(?:là\s+|ở\s+|tại\s+)?|khu\s+vực\s+|'
        r'quê\s+(?:ở|tại)\s+|đang\s+(?:ở|tại)\s+|'
        r'sống\s+(?:ở|tại)\s+|(?:ở|tại)\s+)'
        r'(?P<location>.+?)(?=(?:,\s*|\s+)(?:cần|muốn|sđt|số|điện thoại|liên hệ|gọi|để)\b|[;\n]|\.(?=\s|$|(?:cần|muốn|sđt|số|điện thoại|liên hệ|gọi|để)\b)|$)',
        re.IGNORECASE,
    )
    match = location_prefix.search(text)
    if match:
        location = match.group('location').strip(' ,:-')
        if location and location.lower() not in {'nhà', 'đây', 'đó', 'chỗ này', 'nước ngoài'}:
            return normalize_location_name(location)

    location_keywords = [
        'thành phố hồ chí minh', 'hồ chí minh', 'hà nội', 'đà nẵng', 'hải phòng',
        'cần thơ', 'biên hòa', 'buôn ma thuột', 'thái nguyên', 'nam định',
        'nha trang', 'đà lạt', 'vũng tàu', 'quy nhơn', 'hạ long', 'thanh hóa',
        'bắc ninh', 'quận 10', 'quận 11', 'quận 12', 'quận 1', 'quận 2',
        'quận 3', 'quận 4', 'quận 5', 'quận 6', 'quận 7', 'quận 8', 'quận 9',
        'huế', 'vinh', 'tp.hcm', 'tp hcm', 'tphcm', 'sài gòn',
    ]
    lower = text.lower()
    for keyword in location_keywords:
        if re.search(rf'(?<!\w){re.escape(keyword)}(?!\w)', lower):
            return normalize_location_name(keyword)
    return ''


def build_customer_from_message(payload):
    message = payload.get('message') or payload.get('content') or payload.get('text') or ''
    raw_name = payload.get('name') or payload.get('customer_name') or payload.get('sender_name') or 'Khách hàng Facebook'
    raw_page_name = payload.get('page_name') or payload.get('page') or payload.get('page_title') or ''
    phone = sanitize_customer_phone(payload.get('phone') or '')
    if not phone:
        numbers = extract_phone_numbers(message)
        phone = next((number for number in numbers if number not in configured_hotline_numbers()), '')
    facebook_id = str(payload.get('facebook_id') or payload.get('id') or payload.get('sender_id') or '').strip()
    location = payload.get('location') or extract_location(message)
    date_value = payload.get('message_date') or payload.get('date') or payload.get('created_time') or payload.get('updated_time')
    last_message_date = datetime.utcnow()
    if date_value:
        try:
            if date_value.endswith('Z'):
                date_value = date_value[:-1] + '+00:00'
            last_message_date = datetime.fromisoformat(date_value)
        except ValueError:
            try:
                last_message_date = datetime.strptime(date_value, '%Y-%m-%d %H:%M:%S')
            except ValueError:
                last_message_date = datetime.utcnow()

    # Split name into first/last (Vietnamese: last word = first_name)
    name_clean = raw_name.strip() or 'Khách hàng Facebook'
    name_parts = name_clean.split()
    first_name = payload.get('first_name') or (name_parts[-1] if name_parts else '')
    last_name = payload.get('last_name') or (' '.join(name_parts[:-1]) if len(name_parts) > 1 else '')

    return {
        'name': name_clean,
        'first_name': first_name,
        'last_name': last_name,
        'facebook_id': facebook_id,
        'conversation_id': payload.get('conversation_id') or '',
        'profile_pic': payload.get('profile_pic') or '',
        'gender': payload.get('gender') or '',
        'locale': payload.get('locale') or '',
        'email': payload.get('email') or '',
        'phone': phone,
        'notes': f"Page: {raw_page_name}\nVị trí: {location}\nTin nhắn: {message[:500]}",
        'page_name': raw_page_name,
        'location': location,
        'last_message_date': last_message_date,
        'message_excerpt': message[:500],
        'source': 'facebook',
        'message_count': payload.get('message_count') or 0,
        'tags': payload.get('tags') or '',
    }


def parse_facebook_messages(raw_text):
    if not raw_text or not raw_text.strip():
        return []

    candidate_texts = [raw_text.strip()]
    if '\n' in raw_text:
        candidate_texts.extend(line.strip() for line in raw_text.splitlines() if line.strip())

    for candidate in candidate_texts:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, list):
                return parsed
            if isinstance(parsed, dict):
                return [parsed]
        except (TypeError, ValueError, json.JSONDecodeError):
            pass

        try:
            parsed = ast.literal_eval(candidate)
            if isinstance(parsed, list):
                return parsed
            if isinstance(parsed, dict):
                return [parsed]
        except (ValueError, SyntaxError):
            pass

    items = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        for parser in (json.loads, ast.literal_eval):
            try:
                parsed = parser(line)
                if isinstance(parsed, dict):
                    items.append(parsed)
                elif isinstance(parsed, list):
                    items.extend(parsed)
                break
            except (TypeError, ValueError, SyntaxError):
                continue
    return items


def get_setting_value(key, default=None):
    value = os.environ.get(key)
    if value:
        return value
    with app.app_context():
        setting = Setting.query.filter_by(
            key=key, organization_id=active_organization_id()
        ).first()
        if setting and setting.value:
            return setting.value
    return default


def get_facebook_token():
    return (
        get_setting_value('FACEBOOK_PAGE_ACCESS_TOKEN')
        or get_setting_value('FACEBOOK_SYSTEM_USER_ACCESS_TOKEN')
        or get_setting_value('FACEBOOK_APP_ACCESS_TOKEN')
    )


def get_facebook_sync_limits(max_pages=None, max_conversations_per_page=None):
    configured_page_limit = max_pages
    if configured_page_limit is None:
        configured_page_limit = os.environ.get('FACEBOOK_SYNC_PAGE_LIMIT')
    configured_conversation_limit = max_conversations_per_page
    if configured_conversation_limit is None:
        configured_conversation_limit = os.environ.get(
            'FACEBOOK_SYNC_CONVERSATION_LIMIT',
            str(DEFAULT_SYNC_CONVERSATION_LIMIT),
        )

    page_limit = None
    if configured_page_limit:
        page_limit = max(1, min(int(configured_page_limit), 20))
    conversation_limit = max(
        1, min(int(configured_conversation_limit), MAX_SYNC_CONVERSATION_LIMIT)
    )
    return page_limit, conversation_limit


def get_facebook_api_call_limit():
    """Allow a deployment to reduce one sync's budget without capping it at 100."""
    configured_limit = os.environ.get('FACEBOOK_SYNC_API_CALL_LIMIT')
    if not configured_limit:
        return MAX_API_CALLS_PER_SYNC
    return max(1, min(int(configured_limit), MAX_API_CALLS_PER_SYNC))


def should_fetch_facebook_profiles():
    """Profile lookups are not available for most Messenger Page tokens.

    Facebook exposes a customer's display name in the conversation payload, but
    querying the customer's PSID as a Graph object is commonly rejected with a
    400 response.  Keep this off unless the connected app has explicitly been
    granted the required profile access.
    """
    return os.environ.get('FACEBOOK_FETCH_PROFILE', '').strip().lower() in {
        '1', 'true', 'yes', 'on'
    }


def import_facebook_messages(messages):
    imported = 0
    updated = 0
    for item in messages:
        payload = build_customer_from_message(item)
        if not payload['name']:
            continue

        customer = None
        # Dedup priority: conversation_id > facebook_id > name (no facebook_id only)
        if payload.get('conversation_id'):
            customer = Customer.query.filter(
                Customer.organization_id == active_organization_id(),
                Customer.conversation_id == payload['conversation_id'],
            ).first()
        if customer is None and payload.get('facebook_id'):
            customer = Customer.query.filter(
                Customer.organization_id == active_organization_id(),
                Customer.facebook_id == payload['facebook_id'],
            ).first()
        if customer is None and not payload.get('facebook_id'):
            # Only dedup by name when no facebook_id — avoid merging distinct FB users
            customer = Customer.query.filter(
                Customer.organization_id == active_organization_id(),
                Customer.name == payload['name'], Customer.source == 'facebook',
            ).first()

        if customer is None:
            if not payload['phone'] and item.get('from_facebook_sync'):
                continue
            customer = Customer(
                name=payload['name'],
                organization_id=active_organization_id(),
                first_name=payload['first_name'],
                last_name=payload['last_name'],
                facebook_id=payload['facebook_id'],
                conversation_id=payload['conversation_id'],
                profile_pic=payload['profile_pic'],
                gender=payload['gender'],
                locale=payload['locale'],
                email=payload['email'],
                phone=payload['phone'],
                notes=payload['notes'],
                page_name=payload['page_name'],
                location=payload['location'],
                last_message_date=payload['last_message_date'],
                message_excerpt=payload['message_excerpt'],
                source='facebook',
                message_count=payload['message_count'],
                tags=payload['tags'],
            )
            db.session.add(customer)
            imported += 1
        else:
            customer.name = payload['name'] or customer.name
            customer.first_name = payload['first_name'] or customer.first_name
            customer.last_name = payload['last_name'] or customer.last_name
            customer.facebook_id = payload['facebook_id'] or customer.facebook_id
            customer.conversation_id = payload['conversation_id'] or customer.conversation_id
            customer.profile_pic = payload['profile_pic'] or customer.profile_pic
            customer.gender = payload['gender'] or customer.gender
            customer.locale = payload['locale'] or customer.locale
            customer.phone = payload['phone']
            customer.location = payload['location'] or customer.location
            customer.page_name = payload['page_name'] or customer.page_name
            customer.last_message_date = payload['last_message_date']
            customer.message_excerpt = payload['message_excerpt'] or customer.message_excerpt
            customer.notes = payload['notes']
            customer.source = 'facebook'
            customer.message_count = payload['message_count'] or customer.message_count
            customer.tags = payload['tags'] or customer.tags
            updated += 1
    db.session.commit()
    return imported, updated


def fetch_facebook_json(endpoint, access_token, extra_params=None):
    if endpoint.startswith('http'):
        parsed = urlsplit(endpoint)
        params = parse_qsl(parsed.query, keep_blank_values=True)
        params = [(key, value) for key, value in params if key != 'access_token']
        params.append(('access_token', access_token))
        if extra_params:
            for key, value in extra_params.items():
                if value is None:
                    continue
                params = [(k, v) for k, v in params if k != key]
                params.append((str(key), str(value)))
        url = urlunsplit(parsed._replace(query=urlencode(params)))
    else:
        base_url = f'https://graph.facebook.com/v19.0/{endpoint}'
        params = {'access_token': access_token}
        if extra_params:
            params.update({key: str(value) for key, value in extra_params.items() if value is not None})
        url = f'{base_url}?{urlencode(params)}'

    safe_endpoint = endpoint if not endpoint.startswith('http') else urlsplit(endpoint).path
    t0 = time.time()
    req = Request(url, headers={'User-Agent': 'CRM-HAY/1.0'})
    try:
        with urlopen(req, timeout=FACEBOOK_API_TIMEOUT) as response:
            payload = json.loads(response.read().decode('utf-8'))
    except Exception as exc:
        elapsed = time.time() - t0
        logger.error("Facebook API FAIL %s %.2fs: %s", safe_endpoint, elapsed, exc)
        raise
    elapsed = time.time() - t0
    logger.info("Facebook API OK %s %.2fs", safe_endpoint, elapsed)

    if isinstance(payload, dict) and 'error' in payload:
        error = payload['error']
        message = error.get('message', 'Facebook Graph API returned an error.')
        raise ValueError(message)

    return payload


def normalize_customer_name(participants, page_name):
    if not participants:
        return page_name or 'Khách hàng Facebook'
    for participant in participants:
        if participant.get('id') and participant.get('name'):
            return participant.get('name')
    return page_name or 'Khách hàng Facebook'


def resolve_page_access_tokens(system_token, page_data, fetcher=None):
    fetcher = fetcher or fetch_facebook_json
    resolved = []
    for page in page_data:
        page_id = page.get('id')
        page_name = page.get('name') or 'Facebook Page'
        page_token = page.get('access_token')
        if page_token:
            resolved.append({**page, 'access_token': page_token})
            continue
        if not page_id:
            continue
        try:
            page_payload = fetcher(page_id, system_token, {'fields': 'id,name,access_token'})
        except (HTTPError, URLError, ValueError, KeyError):
            continue
        access_token = page_payload.get('access_token')
        if not access_token:
            continue
        resolved.append({
            'id': page_id,
            'name': page_name,
            'access_token': access_token,
        })
    if not resolved and page_data:
        resolved = [{
            'id': page.get('id'),
            'name': page.get('name') or 'Facebook Page',
            'access_token': system_token,
        } for page in page_data if page.get('id')]
    return resolved


def resolve_facebook_pages(token, fetcher=None):
    fetcher = fetcher or fetch_facebook_json
    try:
        me_payload = fetcher('me', token, {'fields': 'id,name'})
    except (HTTPError, URLError, ValueError, KeyError):
        return []

    if not me_payload:
        return []

    page_id = me_payload.get('id') or me_payload.get('page_id')
    page_name = me_payload.get('name') or 'Facebook Page'
    if not page_id:
        return []
    return [{
        'id': page_id,
        'name': page_name,
        'access_token': token,
    }]


def fetch_all_facebook_pages(token, fetcher=None):
    """Fetch ALL pages from me/accounts, following pagination with cap."""
    fetcher = fetcher or fetch_facebook_json
    all_pages = []
    try:
        payload = fetcher('me/accounts', token, {'fields': 'id,name,access_token', 'limit': '100'})
    except (HTTPError, URLError, ValueError, KeyError):
        return []
    rounds = 0
    while payload and rounds < MAX_PAGE_PAGINATION_ROUNDS:
        rounds += 1
        for page in (payload.get('data') or []):
            all_pages.append(page)
        next_url = (payload.get('paging') or {}).get('next')
        if not next_url:
            break
        try:
            payload = fetcher(next_url, token)
        except (HTTPError, URLError, ValueError, KeyError):
            break
    return all_pages


def fetch_managed_facebook_messages(max_pages=None, max_conversations_per_page=None):
    token = get_facebook_token()
    if not token:
        return []

    try:
        page_data = []
        try:
            all_account_pages = fetch_all_facebook_pages(token)
            if all_account_pages:
                page_data = resolve_page_access_tokens(token, all_account_pages)
        except (HTTPError, URLError, ValueError, KeyError):
            page_data = []

        if not page_data:
            page_data = resolve_facebook_pages(token)

        if not page_data:
            page_id = os.environ.get('FACEBOOK_PAGE_ID')
            if page_id:
                page_data = [{
                    'id': page_id,
                    'name': os.environ.get('FACEBOOK_PAGE_NAME', 'Facebook Page'),
                    'access_token': token,
                }]
            else:
                raise ValueError('Không lấy được danh sách Page từ Facebook. Hãy dùng token doanh nghiệp/page hợp lệ và chắc chắn nó thuộc quyền quản lý page với quyền inbox.')

        page_limit, conversation_limit = get_facebook_sync_limits(max_pages, max_conversations_per_page)

        facebook_messages = []
        api_call_count = 0
        api_call_limit = get_facebook_api_call_limit()
        t_sync_start = time.time()

        pages_to_sync = page_data if page_limit is None else page_data[:page_limit]
        for page_index, page in enumerate(pages_to_sync):
            page_id = page.get('id')
            page_name = page.get('name') or os.environ.get('FACEBOOK_PAGE_NAME', 'Facebook Page')
            page_token = page.get('access_token') or token
            if not page_id:
                continue

            logger.info("START sync page %d/%d id=%s name=%s",
                        page_index + 1, len(pages_to_sync), page_id, page_name)
            t_page_start = time.time()
            endpoint = f'{page_id}/conversations'
            next_url = None
            collected_for_page = 0
            scanned_for_page = 0
            pagination_round = 0

            while pagination_round < MAX_CONVERSATION_PAGES:
                pagination_round += 1
                if api_call_count >= api_call_limit:
                    logger.warning("Hit API call limit=%d, stopping sync", api_call_limit)
                    break

                params = {
                    'fields': 'participants{id,name},messages.limit(100){from{id,name},message,created_time}',
                    'limit': str(CONVERSATIONS_PER_REQUEST),
                }
                payload = fetch_facebook_json(next_url or endpoint, page_token, params)
                api_call_count += 1
                conversations = payload.get('data', [])
                if not conversations:
                    break

                if API_RATE_DELAY:
                    time.sleep(API_RATE_DELAY)

                for conversation in conversations:
                    if scanned_for_page >= conversation_limit:
                        break
                    scanned_for_page += 1
                    participants = conversation.get('participants', {}).get('data', [])
                    messages_payload = conversation.get('messages', {})
                    messages = list(messages_payload.get('data', []))
                    message_next_url = (messages_payload.get('paging') or {}).get('next')
                    while message_next_url and api_call_count < api_call_limit:
                        message_payload = fetch_facebook_json(message_next_url, page_token)
                        api_call_count += 1
                        messages.extend(message_payload.get('data', []))
                        message_next_url = (message_payload.get('paging') or {}).get('next')
                    if message_next_url:
                        continue
                    if not messages:
                        continue
                    latest_message = messages[0]
                    customer_messages = [
                        msg for msg in messages
                        if (msg.get('from') or {}).get('id') and (msg.get('from') or {}).get('id') != page_id
                    ]
                    if not customer_messages:
                        continue
                    latest_customer_message = customer_messages[0]
                    sender = latest_customer_message.get('from', {})
                    customer_participants = [p for p in participants if p.get('id') != page_id]
                    if sender.get('id') and sender.get('id') != page_id:
                        customer_name = sender.get('name') or normalize_customer_name(customer_participants, page_name)
                        customer_id = sender.get('id')
                    elif customer_participants:
                        customer_name = customer_participants[0].get('name') or normalize_customer_name(customer_participants, page_name)
                        customer_id = customer_participants[0].get('id') or ''
                    else:
                        customer_name = sender.get('name') or normalize_customer_name(participants, page_name)
                        customer_id = sender.get('id') or (participants[0].get('id') if participants else '')

                    all_texts = []
                    for msg in customer_messages:
                        txt = msg.get('message') or msg.get('story') or ''
                        if txt:
                            all_texts.append(txt)
                    combined_text = '\n'.join(all_texts)

                    phone_numbers = extract_customer_phone_numbers(messages, page_id)
                    # Keep phone-less existing conversations in the rescan result
                    # so stale hotline/admin numbers can be cleared.
                    phone = phone_numbers[0] if phone_numbers else ''

                    location = extract_location(combined_text) or ''
                    message_text = latest_customer_message.get('message') or latest_customer_message.get('story') or '[Hình ảnh/sticker]'

                    # The conversation payload already contains the sender name.
                    # Do not query /{PSID} by default: Messenger Page tokens are
                    # normally not allowed to read customer profile fields and
                    # Facebook returns HTTP 400 for every customer.
                    profile_pic = ''
                    first_name = sender.get('name') or (customer_name.split()[-1] if customer_name else '')
                    last_name = ''
                    gender = ''
                    locale = ''
                    profile_location = ''
                    if (customer_id and should_fetch_facebook_profiles()
                            and api_call_count < api_call_limit):
                        api_call_count += 1
                        try:
                            profile = fetch_facebook_json(
                                customer_id, page_token,
                                {'fields': 'first_name,last_name,profile_pic,gender,locale,location{name}'}
                            )
                            if not isinstance(profile, dict):
                                profile = {}
                            profile_pic = profile.get('profile_pic') or ''
                            first_name = profile.get('first_name') or ''
                            last_name = profile.get('last_name') or ''
                            gender = profile.get('gender') or ''
                            locale = profile.get('locale') or ''
                            profile_location_data = profile.get('location') or {}
                            if isinstance(profile_location_data, dict):
                                profile_location = profile_location_data.get('name') or ''
                            elif isinstance(profile_location_data, str):
                                profile_location = profile_location_data
                            if API_RATE_DELAY:
                                time.sleep(API_RATE_DELAY)
                        except (HTTPError, URLError, ValueError, KeyError):
                            # Profile access is optional; importing conversations
                            # must continue when the connected app cannot read it.
                            pass
                    if not location and profile_location:
                        location = normalize_location_name(profile_location)

                    conversation_id = conversation.get('id') or ''
                    message_count = len(messages)

                    facebook_messages.append({
                        'name': customer_name,
                        'first_name': first_name,
                        'last_name': last_name,
                        'facebook_id': customer_id,
                        'conversation_id': conversation_id,
                        'profile_pic': profile_pic,
                        'gender': gender,
                        'locale': locale,
                        'phone': phone,
                        'location': location,
                        'message': combined_text[:500] if combined_text else message_text,
                        'message_date': latest_customer_message.get('created_time'),
                        'page_name': page_name,
                        'message_count': message_count,
                        'from_facebook_sync': True,
                    })
                    collected_for_page += 1

                paging = payload.get('paging', {})
                next_page = paging.get('next')
                if scanned_for_page >= conversation_limit or not next_page:
                    break
                next_url = next_page

            logger.info("END sync page %s collected=%d in %.2fs api_calls=%d",
                        page_name, collected_for_page, time.time() - t_page_start, api_call_count)

            if api_call_count >= api_call_limit:
                break

        logger.info("END Facebook sync total=%d api_calls=%d time=%.2fs",
                     len(facebook_messages), api_call_count, time.time() - t_sync_start)
        return facebook_messages
    except (HTTPError, URLError, ValueError, KeyError) as exc:
        message = str(exc)
        if message.startswith('HTTP Error'):
            raise ValueError('Facebook API trả về lỗi HTTP. Kiểm tra token và quyền truy cập Page.')
        if 'Invalid OAuth access token' in message or 'OAuthException' in message:
            raise ValueError('Token Facebook không hợp lệ hoặc hết hạn. Hãy kiểm tra lại FACEBOOK_PAGE_ACCESS_TOKEN / FACEBOOK_SYSTEM_USER_ACCESS_TOKEN.')
        if 'does not have permission' in message or 'permission' in message.lower():
            raise ValueError('Token hiện tại không có quyền đọc inbox / page conversations. Cần Page Access Token hoặc token có quyền page messaging.')
        raise ValueError(f'Facebook API lỗi: {message}')


def init_db():
    with app.app_context():
        db.create_all()
        ensure_organization_columns()
        ensure_user_columns()
        ensure_customer_columns()
        ensure_order_columns()
        ensure_reminder_columns()
        ensure_sales_group_columns()
        clear_configured_hotlines_from_customers()
        default_org_id = default_organization_id()
        admin_username = os.environ.get('CRM_ADMIN_USERNAME', '').strip().lower()
        admin_password = os.environ.get('CRM_ADMIN_PASSWORD', '')
        admin_reset_password = os.environ.get('CRM_ADMIN_RESET_PASSWORD', '')
        if admin_username and len(admin_password) < 8:
            raise RuntimeError('CRM_ADMIN_PASSWORD must be at least 8 characters.')
        configured_admin = User.query.filter_by(username=admin_username).first() if admin_username else None
        if admin_username and admin_password and not configured_admin:
            db.session.add(User(
                username=admin_username,
                password_hash=generate_password_hash(admin_password),
                role='admin',
                organization_id=default_org_id,
            ))
            db.session.commit()
        if configured_admin and admin_reset_password:
            if len(admin_reset_password) < 8:
                raise RuntimeError('CRM_ADMIN_RESET_PASSWORD must be at least 8 characters.')
            configured_admin.password_hash = generate_password_hash(admin_reset_password)
            db.session.commit()
        if not Customer.query.first():
            sample = Customer(
                name='Nguyen Van A',
                organization_id=default_org_id,
                facebook_id='fb_12345',
                email='a@example.com',
                phone='0123456789',
                notes='Khách hàng tiềm năng',
                page_name='Demo Page',
                location='Hà Nội',
                source='demo',
            )
            db.session.add(sample)
            db.session.commit()


def build_zalo_handoff_message(customer):
    """Build the minimal customer handoff message for the sales team."""
    return '\n'.join([
        f'Họ tên: {customer.name}',
        f'Số điện thoại: {customer.phone or "Chưa có"}',
        f'Nơi ở: {customer.location or "Chưa rõ"}',
    ])


def normalize_zalo_sender_id(value):
    if value is None:
        return ''
    if isinstance(value, dict):
        value = value.get('id') or value.get('user_id') or value.get('phone') or value.get('sender_id') or ''
    return str(value).strip()


def sync_zalo_customer_message(payload):
    """Map an incoming Zalo/Facebook message into the CRM customer and return that customer."""
    if not isinstance(payload, dict):
        return None
    text = payload.get('message') or payload.get('text') or payload.get('content') or payload.get('msg') or ''
    sender_id = normalize_zalo_sender_id(payload.get('sender_id') or payload.get('user_id') or payload.get('from_user_id') or payload.get('from'))
    phone = sanitize_customer_phone(payload.get('phone') or payload.get('customer_phone') or payload.get('user_phone') or '')
    name = (payload.get('name') or payload.get('customer_name') or payload.get('sender_name') or '').strip() or 'Khách hàng Zalo'
    message_time = payload.get('sent_at') or payload.get('created_at') or payload.get('timestamp')
    customer = None

    if phone:
        customer = Customer.query.filter(
            Customer.organization_id == active_organization_id(),
            Customer.phone == phone,
        ).first()
    if customer is None and sender_id:
        customer = Customer.query.filter(
            Customer.organization_id == active_organization_id(),
            db.or_(Customer.facebook_id == sender_id, Customer.conversation_id == sender_id),
        ).first()
    if customer is None and name:
        customer = Customer.query.filter(
            Customer.organization_id == active_organization_id(),
            Customer.name == name, Customer.source.in_(['facebook', 'zalo', 'manual']),
        ).first()
    if customer is None:
        customer = Customer(
            name=name,
            organization_id=active_organization_id(),
            phone=phone or None,
            facebook_id=sender_id or None,
            source='zalo',
            page_name=payload.get('page_name') or 'Zalo',
            message_count=1,
        )
        db.session.add(customer)
        db.session.flush()

    customer.name = customer.name or name
    if phone:
        customer.phone = phone
    if sender_id and not customer.facebook_id:
        customer.facebook_id = sender_id
    customer.source = 'zalo'
    customer.page_name = customer.page_name or payload.get('page_name') or 'Zalo'
    customer.message_count = (customer.message_count or 0) + 1
    customer.message_excerpt = (text or customer.message_excerpt or '')[:500]
    if message_time:
        try:
            if isinstance(message_time, str) and message_time.endswith('Z'):
                message_time = message_time[:-1] + '+00:00'
            customer.last_message_date = datetime.fromisoformat(message_time)
        except ValueError:
            pass
    if not customer.last_message_date:
        customer.last_message_date = datetime.utcnow()

    db.session.add(MessageLog(
        customer_id=customer.id,
        sender_type='customer',
        channel='zalo',
        message=text or 'Không có nội dung',
        external_message_id=str(payload.get('message_id') or payload.get('id') or ''),
        sent_at=datetime.utcnow(),
    ))
    db.session.commit()
    return customer


def send_zalo_message(customer, text):
    """Send a customer message over Zalo when an OA token is configured. Without token, keep it as a safe local mock."""
    token = os.environ.get('ZALO_OA_ACCESS_TOKEN') or os.environ.get('ZALO_ACCESS_TOKEN')
    if not text or not customer:
        return None
    if not token:
        logger.info('Zalo send mocked for customer %s: %s', customer.id, text)
        return f'mock-zalo-{uuid.uuid4().hex[:10]}'

    endpoint = 'https://openapi.zalo.me/v3.0/oa/message/send'
    payload = {
        'recipient': {'user_id': customer.facebook_id or customer.phone or str(customer.id)},
        'message': {'text': text},
    }
    data = json.dumps(payload).encode('utf-8')
    request = Request(endpoint, data=data, headers={'Content-Type': 'application/json', 'access_token': token})
    try:
        with urlopen(request, timeout=15) as response:
            body = response.read().decode('utf-8')
        logger.info('Zalo send ok: %s', body)
        return json.loads(body).get('data', {}).get('message_id') or body
    except Exception as exc:
        logger.warning('Zalo send failed: %s', exc)
        return f'failed-zalo-{uuid.uuid4().hex[:10]}'


def is_valid_zalo_group_url(value):
    if not value:
        return True
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return bool(
        parsed.scheme == 'https'
        and parsed.hostname in {'zalo.me', 'www.zalo.me'}
        and port is None
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment
        and re.fullmatch(r'/g/[A-Za-z0-9_-]+/?', parsed.path)
    )


@app.route('/')
def index():
    if not current_user():
        return render_template('landing.html')

    now = datetime.utcnow()
    month_start = datetime(now.year, now.month, 1)
    customer_query = visible_customer_query()
    order_query = Order.query.join(Customer).filter(
        Order.organization_id == active_organization_id(),
        Customer.id.in_(customer_query.with_entities(Customer.id)),
    )
    customer_count = customer_query.count()
    phone_count = customer_query.filter(Customer.phone.isnot(None), Customer.phone != '').count()
    order_count = order_query.count()
    revenue = order_query.with_entities(func.coalesce(func.sum(Order.total_amount), 0)).scalar() or 0
    month_revenue = order_query.with_entities(func.coalesce(func.sum(Order.total_amount), 0)).filter(
        Order.created_at >= month_start,
    ).scalar() or 0
    status_summary = order_query.with_entities(
        Order.status, func.count(Order.id).label('total'),
    ).group_by(Order.status).order_by(func.count(Order.id).desc()).all()
    source_summary = customer_query.with_entities(
        Customer.source, func.count(Customer.id).label('total'),
    ).group_by(Customer.source).order_by(func.count(Customer.id).desc()).all()
    recent_customers = customer_query.order_by(Customer.created_at.desc()).limit(7).all()
    recent_orders = order_query.order_by(Order.created_at.desc()).limit(7).all()
    reminder_count = 0
    pending_reminders = []
    if 'reminder' in inspect(db.engine).get_table_names():
        reminder_query = visible_reminder_query().filter(Reminder.status == 'pending')
        reminder_count = reminder_query.count()
        pending_reminders = reminder_query.order_by(Reminder.due_at.is_(None), Reminder.due_at.asc(), Reminder.created_at.desc()).limit(5).all()
    return render_template(
        'dashboard.html', customer_count=customer_count, phone_count=phone_count,
        order_count=order_count, revenue=revenue, month_revenue=month_revenue,
        status_summary=status_summary, source_summary=source_summary,
        recent_customers=recent_customers, recent_orders=recent_orders,
        reminder_count=reminder_count, pending_reminders=pending_reminders,
    )


def customer_sort_order(sort_key):
    sort_key = (sort_key or 'newest').lower()
    if sort_key == 'date':
        return [Customer.last_message_date.desc(), Customer.created_at.desc(), Customer.id.desc()]
    if sort_key == 'page':
        return [Customer.page_name.asc(), Customer.name.asc(), Customer.id.desc()]
    return [Customer.created_at.desc(), Customer.id.desc()]


@app.route('/reminders')
def reminders():
    query = visible_reminder_query().order_by(Reminder.due_at.is_(None), Reminder.due_at.asc(), Reminder.created_at.desc())
    reminder_stats = {
        'pending': query.filter(Reminder.status == 'pending').count(),
        'done': query.filter(Reminder.status == 'done').count(),
    }
    return render_template('reminders.html', reminders=query.all(), reminder_stats=reminder_stats)


@app.route('/reminders/<int:reminder_id>/complete', methods=['POST'])
def complete_reminder(reminder_id):
    reminder = visible_reminder_query().filter(Reminder.id == reminder_id).first_or_404()
    reminder.status = 'done' if reminder.status != 'done' else 'pending'
    reminder.completed_at = datetime.utcnow() if reminder.status == 'done' else None
    record_audit('reminder.status_change', 'Reminder', reminder.id, {'status': reminder.status})
    db.session.commit()
    flash('Đã cập nhật trạng thái nhắc việc.', 'success')
    return redirect(request.referrer or url_for('reminders'))


@app.route('/customers')
def customers():
    q = request.args.get('q', '')
    sort = request.args.get('sort', 'newest')
    if sort not in {'date', 'newest', 'page'}:
        sort = 'newest'
    sync_job_id = request.args.get('sync_job', '')
    base_query = visible_customer_query()

    if q:
        items = base_query.filter(
            db.or_(
                Customer.name.contains(q),
                Customer.phone.contains(q),
                Customer.facebook_id.contains(q),
                Customer.email.contains(q),
                Customer.tags.contains(q),
            )
        ).order_by(*customer_sort_order(sort)).all()
    else:
        items = base_query.order_by(*customer_sort_order(sort)).all()

    customer_stats = base_query.with_entities(
        Customer.source,
        Customer.page_name,
        func.count(Customer.id).label('total_customers'),
        func.count(Customer.phone).label('customers_with_phone'),
        func.max(Customer.last_message_date).label('latest_message_at'),
    ).group_by(
        Customer.source, Customer.page_name,
    ).order_by(
        func.count(Customer.id).desc(), Customer.source.asc(), Customer.page_name.asc(),
    ).all()
    return render_template(
        'customers.html', customers=items, customer_stats=customer_stats,
        q=q, sync_job_id=sync_job_id, sort=sort,
        sales_groups=SalesGroup.query.filter_by(
            organization_id=active_organization_id(),
        ).order_by(SalesGroup.name).all(),
    )


@app.route('/customers/add', methods=['GET', 'POST'])
def add_customer():
    if request.method == 'POST':
        name = request.form.get('name')
        facebook_id = request.form.get('facebook_id')
        email = request.form.get('email')
        phone = sanitize_customer_phone(request.form.get('phone'))
        notes = request.form.get('notes')
        location = request.form.get('location')
        tags = request.form.get('tags')
        if not name:
            flash('Tên là bắt buộc', 'danger')
            return redirect(url_for('add_customer'))
        c = Customer(
            name=name, organization_id=active_organization_id(), facebook_id=facebook_id,
            email=email, phone=phone, notes=notes, location=location, tags=tags,
            assigned_user_id=current_user().id if current_user().role == 'sales' else None,
        )
        db.session.add(c)
        db.session.flush()
        record_audit('customer.create', 'Customer', c.id)
        db.session.commit()
        flash('Đã thêm khách hàng', 'success')
        return redirect(url_for('customers'))
    return render_template('customer_form.html', action='add')


@app.route('/customers/<int:c_id>')
def customer_detail(c_id):
    c = get_visible_customer(c_id)
    groups = SalesGroup.query.filter_by(
        organization_id=active_organization_id(),
    ).order_by(SalesGroup.name).all()
    handoffs = SalesHandoff.query.filter_by(customer_id=c.id).order_by(SalesHandoff.created_at.desc()).limit(5).all()
    sales_users = visible_user_query().filter_by(role='sales', is_active=True).order_by(User.username).all()
    return render_template('customer_detail.html', c=c, sales_groups=groups, handoffs=handoffs, sales_users=sales_users)


@app.route('/customers/<int:c_id>/handoff-zalo', methods=['POST'])
def handoff_customer_to_zalo(c_id):
    customer = get_visible_customer(c_id)
    group_id = request.form.get('group_id', type=int)
    group = SalesGroup.query.filter_by(
        id=group_id, organization_id=active_organization_id(),
    ).first() if group_id else None
    if not group:
        return {'ok': False, 'message': 'Vui lòng chọn nhóm Sales.'}, 400

    message = build_zalo_handoff_message(customer)
    db.session.add(SalesHandoff(
        organization_id=active_organization_id(),
        customer_id=customer.id,
        group_id=group.id,
        message=message,
    ))
    record_audit('customer.handoff', 'Customer', customer.id, {'group_id': group.id})
    db.session.commit()
    return {
        'ok': True,
        'message': message,
        'group_name': group.name,
        'desktop_app_url': 'zalo://',
    }


def ensure_order_columns():
    columns = {column['name'] for column in inspect(db.engine).get_columns('order')}
    new_columns = {
        'delivery_address': 'TEXT',
        'discount_amount': 'FLOAT DEFAULT 0',
        'vat_amount': 'FLOAT DEFAULT 0',
        'payment_details': 'TEXT',
        'paid_amount': 'FLOAT DEFAULT 0',
        'sales_user_id': 'INTEGER',
        'commission_override': 'FLOAT',
        'commission_override_reason': 'TEXT',
        'commission_override_by': 'INTEGER',
        'commission_override_at': 'DATETIME',
        'points_awarded': 'INTEGER DEFAULT 0',
    }
    for column_name, column_type in new_columns.items():
        if column_name not in columns:
            db.session.execute(text(f'ALTER TABLE "order" ADD COLUMN {column_name} {column_type}'))
    item_columns = {column['name'] for column in inspect(db.engine).get_columns('order_item')}
    if 'cost_price_snapshot' not in item_columns:
        db.session.execute(text('ALTER TABLE order_item ADD COLUMN cost_price_snapshot FLOAT'))
    db.session.execute(text(
        'UPDATE "order" SET sales_user_id = ('
        'SELECT customer.assigned_user_id FROM customer '
        'WHERE customer.id = "order".customer_id) '
        'WHERE sales_user_id IS NULL'
    ))
    db.session.commit()


def normalize_commission_unit(value):
    normalized = unicodedata.normalize('NFKD', (value or '').strip().casefold())
    normalized = ''.join(char for char in normalized if not unicodedata.combining(char))
    normalized = normalized.replace('đ', 'd')
    if normalized in {'lon', 'can', 'hop'}:
        return 'lon'
    if normalized in {'thung', 'thung ', 'case'}:
        return 'thùng'
    return ''


def normalize_commission_header(value):
    normalized = unicodedata.normalize('NFKD', (value or '').strip().casefold())
    normalized = ''.join(char for char in normalized if not unicodedata.combining(char))
    normalized = normalized.replace('đ', 'd')
    return re.sub(r'[^a-z0-9]+', '_', normalized).strip('_')


def commission_sheet_location(value):
    try:
        parsed = urlsplit((value or '').strip())
        port = parsed.port
    except ValueError as exc:
        raise ValueError('Đường dẫn Google Sheets không hợp lệ.') from exc
    match = re.fullmatch(r'/spreadsheets/d/([A-Za-z0-9_-]+)/edit/?', parsed.path)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    fragment = dict(parse_qsl(parsed.fragment, keep_blank_values=True))
    gid = query.get('gid') or fragment.get('gid')
    if (
        parsed.scheme != 'https'
        or parsed.hostname != 'docs.google.com'
        or port is not None
        or parsed.username or parsed.password
        or not match
        or not gid
        or not gid.isdigit()
    ):
        raise ValueError('Vui lòng nhập link Google Sheets có mã trang tính (gid).')
    return match.group(1), gid


def fetch_commission_sheet_csv(spreadsheet_id, gid):
    url = (
        f'https://docs.google.com/spreadsheets/d/{spreadsheet_id}/export'
        f'?format=csv&gid={gid}'
    )
    request_obj = Request(url, headers={'User-Agent': 'CRM-HAY cost price sync'})
    try:
        with urlopen(request_obj, timeout=20) as response:
            final_host = urlsplit(response.geturl()).hostname
            if final_host not in {
                'docs.google.com', 'drive.google.com', 'drive.usercontent.google.com',
            } and not re.fullmatch(r'doc-[a-z0-9-]+-sheets\.googleusercontent\.com', final_host or ''):
                raise ValueError('Google Sheets chuyển hướng đến máy chủ không được phép.')
            content = response.read(2 * 1024 * 1024 + 1)
    except HTTPError as exc:
        raise ValueError(f'Google Sheets trả về lỗi HTTP {exc.code}.') from exc
    except URLError as exc:
        raise ValueError(f'Không kết nối được Google Sheets: {exc.reason}.') from exc
    if len(content) > 2 * 1024 * 1024:
        raise ValueError('Bảng giá vượt quá giới hạn đồng bộ 2 MB.')
    try:
        return content.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ValueError('Dữ liệu Google Sheets không phải CSV UTF-8 hợp lệ.') from exc


def parse_commission_sheet_csv(csv_text):
    reader = csv.reader(io.StringIO(csv_text))
    rows = list(reader)
    if not rows:
        raise ValueError('Trang tính không có dữ liệu.')
    header_map = {
        normalize_commission_header(header): index
        for index, header in enumerate(rows[0])
    }
    aliases = {
        'employee': ('nhan_vien', 'employee', 'sales', 'salesperson'),
        'product_code': ('ma_san_pham', 'product_code', 'code'),
        'unit': ('dvt', 'unit', 'don_vi_tinh'),
        'cost_price': ('gia_von', 'cost_price', 'cost'),
    }
    columns = {}
    for key, choices in aliases.items():
        columns[key] = next((header_map[name] for name in choices if name in header_map), None)
        if columns[key] is None:
            raise ValueError('Thiếu cột bắt buộc trong bảng giá: ' + key + '.')

    employees = set()
    prices = {}
    blank_cost_rows = 0
    for line_number, row in enumerate(rows[1:], start=2):
        if not any((cell or '').strip() for cell in row):
            continue
        values = {
            key: (row[index].strip() if index < len(row) else '')
            for key, index in columns.items()
        }
        employee = values['employee']
        code = values['product_code'].strip().upper()
        unit = normalize_commission_unit(values['unit'])
        raw_price = values['cost_price'].strip()
        if not employee or not code or not unit:
            raise ValueError(f'Dòng {line_number}: thiếu nhân viên, mã sản phẩm hoặc ĐVT.')
        employees.add(employee)
        if not raw_price:
            blank_cost_rows += 1
            continue
        numeric_price = re.sub(r'[^\d,.-]', '', raw_price)
        if '.' in numeric_price and ',' in numeric_price:
            if numeric_price.rfind(',') > numeric_price.rfind('.'):
                numeric_price = numeric_price.replace('.', '').replace(',', '.')
            else:
                numeric_price = numeric_price.replace(',', '')
        elif ',' in numeric_price:
            groups = numeric_price.split(',')
            numeric_price = (
                ''.join(groups) if len(groups) > 1 and len(groups[-1]) == 3
                else numeric_price.replace(',', '.')
            )
        elif '.' in numeric_price:
            groups = numeric_price.split('.')
            if len(groups) > 1 and all(len(group) == 3 for group in groups[1:]):
                numeric_price = ''.join(groups)
        try:
            price = float(numeric_price)
        except ValueError as exc:
            raise ValueError(f'Dòng {line_number}: giá vốn không hợp lệ.') from exc
        if not math.isfinite(price) or price < 0:
            raise ValueError(f'Dòng {line_number}: giá vốn phải là số không âm.')
        key = (employee, code, unit)
        if key in prices and prices[key] != price:
            raise ValueError(f'Dòng {line_number}: mã/ĐVT bị trùng nhưng giá vốn khác nhau.')
        prices[key] = price
    if not employees:
        raise ValueError('Không tìm thấy dòng bảng giá có mã nhân viên hợp lệ.')
    return {
        'employees': employees,
        'prices': prices,
        'blank_cost_rows': blank_cost_rows,
        'source_rows': len(prices) + blank_cost_rows,
    }


def mapped_employee_codes(organization_id, user_id):
    return [
        row.employee_code for row in SalesCostMapping.query.filter_by(
            organization_id=organization_id,
            user_id=user_id,
        ).all()
    ]


def commission_cost_lookup(organization_id, user_id, items):
    employee_codes = mapped_employee_codes(organization_id, user_id)
    product_codes = {
        item.product_code.strip().upper()
        for item in items if item.product_code and item.product_code.strip()
    }
    units = {
        normalize_commission_unit(item.unit)
        for item in items if normalize_commission_unit(item.unit)
    }
    if not employee_codes or not product_codes or not units:
        return {}
    candidates = {}
    costs = SalesProductCost.query.filter(
        SalesProductCost.organization_id == organization_id,
        SalesProductCost.employee_code.in_(employee_codes),
        func.upper(SalesProductCost.product_code).in_(product_codes),
        SalesProductCost.unit.in_(units),
    ).all()
    for cost in costs:
        key = (cost.product_code.strip().upper(), cost.unit)
        candidates.setdefault(key, set()).add(cost.cost_price)
    return {
        key: next(iter(prices)) if len(prices) == 1 else None
        for key, prices in candidates.items()
    }


def snapshot_order_item_costs(order, only_missing=True):
    items = [
        item for item in order.items
        if not only_missing or item.cost_price_snapshot is None
    ]
    if not order.sales_user_id or not items:
        return
    lookup = commission_cost_lookup(
        order.organization_id,
        order.sales_user_id,
        items,
    )
    for item in items:
        key = (
            (item.product_code or '').strip().upper(),
            normalize_commission_unit(item.unit),
        )
        item.cost_price_snapshot = lookup.get(key)


def backfill_missing_commission_snapshots(organization_id, user_id=None):
    query = Order.query.options(selectinload(Order.items)).filter(
        Order.organization_id == organization_id,
    )
    if user_id is not None:
        query = query.filter(Order.sales_user_id == user_id)
    orders = query.all()
    items_by_user = {}
    for order in orders:
        if not order.sales_user_id:
            continue
        items_by_user.setdefault(order.sales_user_id, []).extend(
            item for item in order.items if item.cost_price_snapshot is None
        )
    for sales_user_id, items in items_by_user.items():
        lookup = commission_cost_lookup(organization_id, sales_user_id, items)
        for item in items:
            key = (
                (item.product_code or '').strip().upper(),
                normalize_commission_unit(item.unit),
            )
            item.cost_price_snapshot = lookup.get(key)


def order_commission_summary(order):
    if order.status != 'Hoàn tất':
        return {'status': 'not_completed', 'commission': None, 'missing_items': 0}
    if (order.paid_amount or 0) < (order.total_amount or 0):
        return {'status': 'not_fully_paid', 'commission': None, 'missing_items': 0}
    if not order.sales_user_id:
        return {'status': 'missing_sales', 'commission': None, 'missing_items': 0}
    if order.commission_override is not None:
        return {
            'status': 'overridden',
            'commission': order.commission_override,
            'missing_items': 0,
        }
    if not order.items:
        return {'status': 'missing_cost', 'commission': None, 'missing_items': 1}

    subtotal = sum(max(item.quantity, 0) * max(item.unit_price, 0) for item in order.items)
    if subtotal <= 0:
        return {'status': 'missing_cost', 'commission': None, 'missing_items': len(order.items)}
    discount = min(max(order.discount_amount or 0, 0), subtotal)
    commission = 0
    missing_items = 0
    for item in order.items:
        if item.cost_price_snapshot is None:
            missing_items += 1
            continue
        gross = max(item.quantity, 0) * max(item.unit_price, 0)
        allocated_discount = discount * gross / subtotal
        net_revenue = max(gross - allocated_discount, 0)
        cost_total = max(item.quantity, 0) * max(item.cost_price_snapshot, 0)
        commission += max(net_revenue - cost_total, 0)
    if missing_items:
        return {
            'status': 'missing_cost',
            'commission': None,
            'missing_items': missing_items,
        }
    return {'status': 'calculated', 'commission': round(commission), 'missing_items': 0}


def update_customer_points(customer_id):
    c = db.session.get(Customer, customer_id)
    if not c:
        return
    completed_orders = Order.query.filter_by(customer_id=c.id, status='Hoàn tất').all()
    total_pts = 0
    for o in completed_orders:
        pts = int((o.total_amount or 0) // 1000000)
        o.points_awarded = pts
        total_pts += pts
    c.points = total_pts
    db.session.commit()


def recalculate_all_points():
    for c in Customer.query.all():
        update_customer_points(c.id)


def ensure_reminder_columns():
    tables = {table_name for table_name in inspect(db.engine).get_table_names()}
    if 'reminder' not in tables:
        db.session.execute(text('CREATE TABLE reminder (id INTEGER NOT NULL, customer_id INTEGER NOT NULL, assigned_user_id INTEGER, title VARCHAR(200) NOT NULL, note TEXT, due_at DATETIME, priority VARCHAR(20) NOT NULL DEFAULT "medium", status VARCHAR(20) NOT NULL DEFAULT "pending", created_at DATETIME NOT NULL, completed_at DATETIME, PRIMARY KEY (id), FOREIGN KEY(customer_id) REFERENCES customer (id), FOREIGN KEY(assigned_user_id) REFERENCES "user" (id))'))
        db.session.commit()
    columns = {column['name'] for column in inspect(db.engine).get_columns('reminder')}
    required_columns = {
        'customer_id': 'INTEGER',
        'assigned_user_id': 'INTEGER',
        'title': 'VARCHAR(200)',
        'note': 'TEXT',
        'due_at': 'DATETIME',
        'priority': 'VARCHAR(20)',
        'status': 'VARCHAR(20)',
        'created_at': 'DATETIME',
        'completed_at': 'DATETIME',
    }
    for column_name, column_type in required_columns.items():
        if column_name not in columns:
            db.session.execute(text(f'ALTER TABLE reminder ADD COLUMN {column_name} {column_type}'))
    db.session.commit()


def visible_reminder_query():
    query = Reminder.query.join(Customer).filter(
        Reminder.organization_id == active_organization_id(),
        Customer.id.in_(visible_customer_query().with_entities(Customer.id)),
    )
    user = current_user()
    if user and user.role != 'admin':
        query = query.filter(db.or_(Reminder.assigned_user_id == user.id, Reminder.assigned_user_id.is_(None)))
    return query


@app.route('/sales-groups')
def sales_groups():
    return render_template(
        'sales_groups.html',
        groups=SalesGroup.query.filter_by(
            organization_id=active_organization_id(),
        ).order_by(SalesGroup.name).all(),
    )


@app.route('/sales-groups/add', methods=['POST'])
def add_sales_group():
    name = (request.form.get('name') or '').strip()
    description = (request.form.get('description') or '').strip()
    zalo_url = (request.form.get('zalo_url') or '').strip()
    if not name:
        flash('Tên nhóm Sales là bắt buộc.', 'danger')
    elif SalesGroup.query.filter_by(
        name=name, organization_id=active_organization_id(),
    ).first():
        flash('Nhóm Sales này đã tồn tại.', 'warning')
    elif not is_valid_zalo_group_url(zalo_url):
        flash('Link nhóm phải có dạng https://zalo.me/g/....', 'danger')
    else:
        db.session.add(SalesGroup(
            organization_id=active_organization_id(),
            name=name,
            description=description or None,
            zalo_url=zalo_url or None,
        ))
        db.session.commit()
        flash('Đã thêm nhóm Sales.', 'success')
    return redirect(url_for('sales_groups'))


@app.route('/sales-groups/<int:group_id>/delete', methods=['POST'])
def delete_sales_group(group_id):
    group = SalesGroup.query.filter_by(
        id=group_id, organization_id=active_organization_id(),
    ).first()
    if not group:
        flash('Không tìm thấy nhóm Sales.', 'danger')
    elif group.handoffs:
        flash('Không thể xóa nhóm đã có lịch sử chuyển khách.', 'warning')
    else:
        db.session.delete(group)
        db.session.commit()
        flash('Đã xóa nhóm Sales.', 'info')
    return redirect(url_for('sales_groups'))


@app.route('/sales-groups/<int:group_id>/link', methods=['POST'])
def update_sales_group_link(group_id):
    group = SalesGroup.query.filter_by(
        id=group_id, organization_id=active_organization_id(),
    ).first()
    if not group:
        flash('Không tìm thấy nhóm Sales.', 'danger')
        return redirect(url_for('sales_groups'))
    zalo_url = (request.form.get('zalo_url') or '').strip()
    if not is_valid_zalo_group_url(zalo_url):
        flash('Link nhóm phải có dạng https://zalo.me/g/....', 'danger')
    else:
        group.zalo_url = zalo_url or None
        db.session.commit()
        flash('Đã cập nhật link nhóm Zalo.', 'success')
    return redirect(url_for('sales_groups'))


@app.route('/orders')
def orders():
    status = (request.args.get('status') or '').strip()
    q = (request.args.get('q') or '').strip()
    query = Order.query.join(Customer).filter(
        Order.organization_id == active_organization_id(),
        Customer.id.in_(visible_customer_query().with_entities(Customer.id)),
    )
    if status:
        query = query.filter(Order.status == status)
    if q:
        query = query.filter(db.or_(Order.code.contains(q), Customer.name.contains(q), Customer.phone.contains(q)))
    order_items = query.order_by(Order.created_at.desc()).all()
    statuses = [item[0] for item in db.session.query(Order.status).distinct().order_by(Order.status).all()]
    return render_template('orders.html', orders=order_items, statuses=statuses, status=status, q=q)


@app.route('/orders/create/<int:customer_id>', methods=['GET', 'POST'])
def create_order(customer_id):
    customer = get_visible_customer(customer_id)
    if request.method == 'POST':
        try:
            discount_amount = float(request.form.get('discount_amount') or 0)
            vat_amount = float(request.form.get('vat_amount') or 0)
            paid_amount = float(request.form.get('paid_amount') or 0)
        except ValueError:
            flash('Chiết khấu, VAT và số tiền đã thu cần là số hợp lệ.', 'danger')
            return redirect(url_for('create_order', customer_id=customer.id))
        if not all(math.isfinite(value) for value in (discount_amount, vat_amount, paid_amount)) or paid_amount < 0:
            flash('Số tiền đã thu phải là số không âm hợp lệ.', 'danger')
            return redirect(url_for('create_order', customer_id=customer.id))
        items = []
        for code, name, unit, qty, price in zip(request.form.getlist('product_code'), request.form.getlist('product_name'), request.form.getlist('unit'), request.form.getlist('quantity'), request.form.getlist('unit_price')):
            if not name.strip():
                continue
            try:
                item = OrderItem(product_code=code.strip(), product_name=name.strip(), unit=unit.strip(), quantity=max(float(qty or 0), 0), unit_price=max(float(price or 0), 0))
            except ValueError:
                flash('Số lượng và đơn giá phải là số hợp lệ.', 'danger')
                return redirect(url_for('create_order', customer_id=customer.id))
            items.append(item)
        if not items:
            flash('Hãy nhập ít nhất một sản phẩm.', 'danger')
            return redirect(url_for('create_order', customer_id=customer.id))
        total_amount = max(sum(item.quantity * item.unit_price for item in items) - max(discount_amount, 0) + max(vat_amount, 0), 0)
        order = Order(
            organization_id=active_organization_id(),
            customer_id=customer.id,
            code=f"DH{datetime.utcnow():%Y%m%d%H%M%S}{customer.id}",
            total_amount=total_amount,
            status=request.form.get('status') or 'Mới',
            note=request.form.get('note', '').strip(),
            delivery_address=request.form.get('delivery_address', '').strip(), payment_details=request.form.get('payment_details', '').strip(),
            discount_amount=max(discount_amount, 0), vat_amount=max(vat_amount, 0),
            paid_amount=paid_amount,
            sales_user_id=(
                current_user().id if current_user().role == 'sales'
                else customer.assigned_user_id
            ),
        )
        db.session.add(order)
        order.items.extend(items)
        db.session.flush()
        snapshot_order_item_costs(order)
        record_audit('order.create', 'Order', order.id, {'customer_id': customer.id, 'total_amount': total_amount})
        db.session.commit()
        update_customer_points(customer.id)
        flash(f'Đã tạo đơn {order.code} cho {customer.name}.', 'success')
        return redirect(url_for('order_document', order_id=order.id))
    return render_template('order_form.html', customer=customer, now=datetime.utcnow)




@app.route('/orders/<int:order_id>/status', methods=['POST'])
def update_order_status(order_id):
    order = Order.query.join(Customer).filter(
        Order.id == order_id,
        Customer.id.in_(visible_customer_query().with_entities(Customer.id)),
    ).first_or_404()
    new_status = request.form.get('status', '').strip()
    if new_status:
        order.status = new_status
        db.session.commit()
        update_customer_points(order.customer_id)
        flash(f'Đã cập nhật trạng thái đơn {order.code} thành "{new_status}".', 'success')
    return redirect(request.referrer or url_for('orders'))


@app.route('/orders/<int:order_id>/payment', methods=['POST'])
def update_order_payment(order_id):
    order = Order.query.join(Customer).filter(
        Order.id == order_id,
        Order.organization_id == active_organization_id(),
        Customer.id.in_(visible_customer_query().with_entities(Customer.id)),
    ).first_or_404()
    if current_user().role != 'admin' and order.sales_user_id != current_user().id:
        return 'Bạn không có quyền cập nhật thanh toán cho đơn này.', 403
    try:
        paid_amount = float(request.form.get('paid_amount') or 0)
    except ValueError:
        flash('Số tiền đã thu phải là số hợp lệ.', 'danger')
        return redirect(url_for('commission_order_detail', order_id=order.id))
    if not math.isfinite(paid_amount) or paid_amount < 0:
        flash('Số tiền đã thu phải là số không âm hợp lệ.', 'danger')
        return redirect(url_for('commission_order_detail', order_id=order.id))
    order.paid_amount = paid_amount
    record_audit('order.payment_update', 'Order', order.id, {'paid_amount': paid_amount})
    db.session.commit()
    flash('Đã cập nhật số tiền khách đã thanh toán.', 'success')
    return redirect(url_for('commission_order_detail', order_id=order.id))


@app.route('/orders/<int:order_id>/commission')
def commission_order_detail(order_id):
    order = Order.query.options(
        selectinload(Order.items),
        selectinload(Order.customer),
    ).join(Customer).filter(
        Order.id == order_id,
        Order.organization_id == active_organization_id(),
        Customer.id.in_(visible_customer_query().with_entities(Customer.id)),
    ).first_or_404()
    if current_user().role != 'admin' and order.sales_user_id != current_user().id:
        return 'Không tìm thấy đơn hàng.', 404
    return render_template(
        'commission_order_detail.html',
        order=order,
        commission_summary=order_commission_summary(order),
        is_commission_admin=current_user().role == 'admin',
    )


@app.route('/orders/<int:order_id>')
def order_document(order_id):
    order = Order.query.join(Customer).filter(
        Order.id == order_id,
        Order.organization_id == active_organization_id(),
        Customer.id.in_(visible_customer_query().with_entities(Customer.id)),
    ).first()
    if not order:
        return 'Không tìm thấy đơn hàng.', 404
    return render_template(
        'order_document.html',
        order=order,
        commission_summary=order_commission_summary(order),
        is_commission_admin=current_user().role == 'admin',
    )


@app.route('/orders/<int:order_id>/commission-override', methods=['POST'])
def override_order_commission(order_id):
    order = Order.query.filter_by(
        id=order_id,
        organization_id=active_organization_id(),
    ).first_or_404()
    if order.status != 'Hoàn tất' or (order.paid_amount or 0) < (order.total_amount or 0):
        flash('Chỉ điều chỉnh hoa hồng khi đơn đã hoàn tất và thu đủ tiền.', 'warning')
        return redirect(url_for('commission_order_detail', order_id=order.id))
    try:
        value = float(request.form.get('commission_override') or '')
    except ValueError:
        flash('Hoa hồng điều chỉnh phải là số hợp lệ.', 'danger')
        return redirect(url_for('order_document', order_id=order.id))
    reason = (request.form.get('reason') or '').strip()
    if not math.isfinite(value) or value < 0 or not reason:
        flash('Hoa hồng phải không âm và cần ghi rõ lý do điều chỉnh.', 'danger')
        return redirect(url_for('commission_order_detail', order_id=order.id))
    order.commission_override = value
    order.commission_override_reason = reason[:400]
    order.commission_override_by = current_user().id
    order.commission_override_at = datetime.utcnow()
    record_audit('commission.order_override', 'Order', order.id, {
        'commission': value,
        'reason': order.commission_override_reason,
    })
    db.session.commit()
    flash('Đã lưu điều chỉnh hoa hồng.', 'success')
    return redirect(url_for('commission_order_detail', order_id=order.id))


@app.route('/reports/commission')
def commission_report():
    user = current_user()
    organization_id = active_organization_id()
    start_value = (request.args.get('start') or '').strip()
    end_value = (request.args.get('end') or '').strip()
    try:
        start_date = datetime.strptime(start_value, '%Y-%m-%d').date() if start_value else None
        end_date = datetime.strptime(end_value, '%Y-%m-%d').date() if end_value else None
    except ValueError:
        flash('Ngày lọc báo cáo không hợp lệ.', 'danger')
        return redirect(url_for('commission_report'))
    if start_date and end_date and end_date < start_date:
        flash('Ngày kết thúc phải sau hoặc bằng ngày bắt đầu.', 'danger')
        return redirect(url_for('commission_report'))

    query = Order.query.options(
        selectinload(Order.items),
        selectinload(Order.customer),
        selectinload(Order.sales_user),
    ).filter(Order.organization_id == organization_id)
    if user.role != 'admin':
        query = query.filter(Order.sales_user_id == user.id)
    if start_date:
        query = query.filter(Order.created_at >= datetime.combine(start_date, datetime.min.time()))
    if end_date:
        query = query.filter(
            Order.created_at < datetime.combine(end_date + timedelta(days=1), datetime.min.time())
        )
    orders_list = query.order_by(Order.created_at.desc(), Order.id.desc()).all()
    report_rows = []
    sales_totals = {}
    commission_total = 0
    calculated_count = 0
    missing_count = 0
    pending_count = 0
    for order in orders_list:
        summary = order_commission_summary(order)
        report_rows.append({'order': order, 'summary': summary})
        if summary['commission'] is not None:
            commission_total += summary['commission']
            calculated_count += 1
            bucket = sales_totals.setdefault(order.sales_user_id, {
                'sales_user': order.sales_user,
                'commission': 0,
                'orders': 0,
            })
            bucket['commission'] += summary['commission']
            bucket['orders'] += 1
        elif summary['status'] in {'missing_cost', 'missing_sales'}:
            missing_count += 1
        else:
            pending_count += 1
    return render_template(
        'commission_report.html',
        report_rows=report_rows,
        sales_totals=sorted(
            sales_totals.values(),
            key=lambda row: row['commission'],
            reverse=True,
        ),
        commission_total=commission_total,
        calculated_count=calculated_count,
        missing_count=missing_count,
        pending_count=pending_count,
        start_value=start_value,
        end_value=end_value,
        is_commission_admin=user.role == 'admin',
    )


@app.route('/orders/<int:order_id>/export.pdf')
def export_order_pdf(order_id):
    order = Order.query.join(Customer).filter(
        Order.id == order_id,
        Order.organization_id == active_organization_id(),
        Customer.id.in_(visible_customer_query().with_entities(Customer.id)),
    ).first()
    if not order:
        return 'Không tìm thấy đơn hàng.', 404
    from order_pdf import build_order_pdf
    return send_file(build_order_pdf(order), mimetype='application/pdf', as_attachment=True, download_name=f'don-dat-hang-{order.code}.pdf')


@app.route('/customers/<int:c_id>/edit', methods=['GET', 'POST'])
def edit_customer(c_id):
    c = get_visible_customer(c_id)
    if request.method == 'POST':
        c.name = request.form.get('name')
        c.facebook_id = request.form.get('facebook_id')
        c.email = request.form.get('email')
        c.phone = sanitize_customer_phone(request.form.get('phone'))
        c.notes = request.form.get('notes')
        c.location = request.form.get('location')
        c.tags = request.form.get('tags')
        record_audit('customer.update', 'Customer', c.id)
        db.session.commit()
        flash('Đã cập nhật khách hàng', 'success')
        return redirect(url_for('customer_detail', c_id=c.id))
    return render_template('customer_form.html', action='edit', c=c)


@app.route('/customers/<int:c_id>/reminders/add', methods=['POST'])
def add_customer_reminder(c_id):
    customer = get_visible_customer(c_id)
    title = (request.form.get('title') or '').strip()
    note = (request.form.get('note') or '').strip()
    due_at_raw = (request.form.get('due_at') or '').strip()
    priority = (request.form.get('priority') or 'medium').strip().lower()
    if not title:
        flash('Tên nhắc việc là bắt buộc.', 'danger')
        return redirect(url_for('customer_detail', c_id=customer.id))
    try:
        due_at = datetime.fromisoformat(due_at_raw) if due_at_raw else datetime.utcnow() + timedelta(days=1)
    except ValueError:
        due_at = datetime.utcnow() + timedelta(days=1)
    reminder = Reminder(
        organization_id=active_organization_id(),
        customer_id=customer.id,
        assigned_user_id=current_user().id if current_user() else None,
        title=title,
        note=note or None,
        due_at=due_at,
        priority=priority if priority in {'low', 'medium', 'high'} else 'medium',
        status='pending',
    )
    db.session.add(reminder)
    db.session.flush()
    record_audit('reminder.create', 'Reminder', reminder.id, {'customer_id': customer.id})
    db.session.commit()
    flash('Đã thêm nhắc việc cho khách hàng.', 'success')
    return redirect(url_for('customer_detail', c_id=customer.id))


@app.route('/customers/<int:c_id>/send-zalo', methods=['POST'])
@login_required
def send_customer_zalo(c_id):
    customer = get_visible_customer(c_id)
    message = (request.form.get('zalo_message') or '').strip()
    if not message:
        flash('Nội dung tin nhắn không được để trống.', 'danger')
        return redirect(url_for('customer_detail', c_id=customer.id))
    external_message_id = send_zalo_message(customer, message)
    db.session.add(MessageLog(
        customer_id=customer.id,
        sender_type='sales',
        channel='zalo',
        message=message,
        external_message_id=external_message_id,
        sent_at=datetime.utcnow(),
    ))
    customer.last_message_date = datetime.utcnow()
    customer.message_excerpt = message[:500]
    record_audit('customer.message_sent', 'Customer', customer.id, {'channel': 'zalo'})
    db.session.commit()
    flash('Đã gửi tin nhắn qua Zalo từ CRM.', 'success')
    return redirect(url_for('customer_detail', c_id=customer.id))


@app.route('/api/zalo/webhook', methods=['GET', 'POST'])
def zalo_webhook():
    if request.method == 'GET':
        return {'ok': True, 'status': 'ready'}
    payload = request.get_json(silent=True) or {}
    if not payload:
        payload = request.form.to_dict(flat=True)
    customer = sync_zalo_customer_message(payload)
    return {'ok': True, 'customer_id': customer.id if customer else None}


@app.route('/customers/<int:c_id>/delete', methods=['POST'])
def delete_customer(c_id):
    c = get_visible_customer(c_id)
    if c.orders:
        flash('Không thể xóa khách đã có đơn hàng. Hãy lưu trữ hoặc xử lý đơn trước.', 'warning')
        return redirect(url_for('customer_detail', c_id=c.id))
    db.session.delete(c)
    record_audit('customer.delete', 'Customer', c.id)
    db.session.commit()
    flash('Đã xóa khách hàng', 'info')
    return redirect(url_for('customers'))


@app.route('/settings')
def settings():
    items = Setting.query.filter_by(organization_id=active_organization_id()).order_by(Setting.key).all()
    organization_id = active_organization_id()
    sheet_setting = Setting.query.filter_by(
        organization_id=organization_id,
        key='COMMISSION_GOOGLE_SHEET_URL',
    ).first()
    last_sync = Setting.query.filter_by(
        organization_id=organization_id,
        key='COMMISSION_GOOGLE_SHEET_LAST_SYNC',
    ).first()
    employee_codes = [
        row[0] for row in db.session.query(SalesProductCost.employee_code).filter_by(
            organization_id=organization_id,
        ).distinct().order_by(SalesProductCost.employee_code).all()
    ]
    mappings = {
        mapping.employee_code: mapping.user_id
        for mapping in SalesCostMapping.query.filter_by(
            organization_id=organization_id,
        ).all()
    }
    sales_users = User.query.filter_by(
        organization_id=organization_id,
        role='sales',
        is_active=True,
    ).order_by(User.username).all()
    return render_template(
        'settings.html',
        items=items,
        commission_sheet_url=sheet_setting.value if sheet_setting else '',
        commission_last_sync=last_sync.value if last_sync else '',
        commission_employee_codes=employee_codes,
        commission_mappings=mappings,
        commission_sales_users=sales_users,
    )


@app.route('/settings/commission-sheet', methods=['POST'])
def save_commission_sheet():
    raw_url = (request.form.get('sheet_url') or '').strip()
    try:
        spreadsheet_id, gid = commission_sheet_location(raw_url)
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('settings'))
    setting = Setting.query.filter_by(
        organization_id=active_organization_id(),
        key='COMMISSION_GOOGLE_SHEET_URL',
    ).first()
    canonical_url = (
        f'https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit?gid={gid}'
    )
    if setting:
        setting.value = canonical_url
    else:
        db.session.add(Setting(
            organization_id=active_organization_id(),
            key='COMMISSION_GOOGLE_SHEET_URL',
            value=canonical_url,
            description='Link Google Sheets bảng giá vốn',
        ))
    record_audit('commission.sheet_configure', 'Setting', 'COMMISSION_GOOGLE_SHEET_URL')
    db.session.commit()
    flash('Đã lưu link Google Sheets bảng giá vốn.', 'success')
    return redirect(url_for('settings'))


@app.route('/settings/commission-sheet/sync', methods=['POST'])
def sync_commission_sheet():
    organization_id = active_organization_id()
    setting = Setting.query.filter_by(
        organization_id=organization_id,
        key='COMMISSION_GOOGLE_SHEET_URL',
    ).first()
    if not setting or not setting.value:
        flash('Hãy lưu link Google Sheets trước khi đồng bộ.', 'warning')
        return redirect(url_for('settings'))
    try:
        spreadsheet_id, gid = commission_sheet_location(setting.value)
        parsed = parse_commission_sheet_csv(
            fetch_commission_sheet_csv(spreadsheet_id, gid)
        )
    except ValueError as exc:
        logger.warning('Commission cost sheet sync failed for organization %s: %s', organization_id, exc)
        flash(f'Không đồng bộ được bảng giá: {exc}', 'danger')
        return redirect(url_for('settings'))

    employee_codes = sorted(parsed['employees'])
    SalesProductCost.query.filter(
        SalesProductCost.organization_id == organization_id,
        SalesProductCost.employee_code.in_(employee_codes),
    ).delete(synchronize_session=False)
    for (employee_code, product_code, unit), price in parsed['prices'].items():
        db.session.add(SalesProductCost(
            organization_id=organization_id,
            employee_code=employee_code,
            product_code=product_code,
            unit=unit,
            cost_price=price,
        ))
    for employee_code in employee_codes:
        exact_user = User.query.filter(
            User.organization_id == organization_id,
            User.role == 'sales',
            User.is_active.is_(True),
            func.lower(User.username) == employee_code.casefold(),
        ).first()
        if exact_user and not SalesCostMapping.query.filter_by(
            organization_id=organization_id,
            employee_code=employee_code,
        ).first():
            db.session.add(SalesCostMapping(
                organization_id=organization_id,
                employee_code=employee_code,
                user_id=exact_user.id,
            ))
    last_sync = Setting.query.filter_by(
        organization_id=organization_id,
        key='COMMISSION_GOOGLE_SHEET_LAST_SYNC',
    ).first()
    sync_summary = (
        f'{datetime.utcnow():%Y-%m-%d %H:%M UTC}; '
        f'{len(parsed["prices"])} giá; {parsed["blank_cost_rows"]} dòng chưa có giá'
    )
    if last_sync:
        last_sync.value = sync_summary
    else:
        db.session.add(Setting(
            organization_id=organization_id,
            key='COMMISSION_GOOGLE_SHEET_LAST_SYNC',
            value=sync_summary,
            description='Kết quả đồng bộ bảng giá vốn gần nhất',
        ))
    mapped_users = db.session.query(SalesCostMapping.user_id).filter_by(
        organization_id=organization_id,
    ).distinct().all()
    for (user_id,) in mapped_users:
        backfill_missing_commission_snapshots(organization_id, user_id)
    record_audit('commission.sheet_sync', 'Setting', 'COMMISSION_GOOGLE_SHEET_URL', {
        'price_rows': len(parsed['prices']),
        'blank_cost_rows': parsed['blank_cost_rows'],
        'employee_count': len(employee_codes),
    })
    db.session.commit()
    unmapped = [
        employee for employee in employee_codes
        if not SalesCostMapping.query.filter_by(
            organization_id=organization_id,
            employee_code=employee,
        ).first()
    ]
    message = (
        f'Đã đồng bộ {len(parsed["prices"])} giá vốn; '
        f'{parsed["blank_cost_rows"]} dòng đang trống giá.'
    )
    if unmapped:
        message += ' Chưa ghép nhân viên: ' + ', '.join(unmapped) + '.'
        flash(message, 'warning')
    else:
        flash(message, 'success')
    return redirect(url_for('settings'))


@app.route('/settings/commission-sheet/map', methods=['POST'])
def map_commission_employee():
    organization_id = active_organization_id()
    employee_code = (request.form.get('employee_code') or '').strip()
    user_id = request.form.get('user_id', type=int)
    if not employee_code:
        flash('Mã nhân viên trong bảng tính không hợp lệ.', 'danger')
        return redirect(url_for('settings'))
    mapping = SalesCostMapping.query.filter_by(
        organization_id=organization_id,
        employee_code=employee_code,
    ).first()
    if not user_id:
        if mapping:
            db.session.delete(mapping)
            record_audit('commission.employee_unmap', 'SalesCostMapping', mapping.id)
            db.session.commit()
            flash('Đã bỏ ghép mã nhân viên.', 'success')
        return redirect(url_for('settings'))
    user = User.query.filter_by(
        id=user_id,
        organization_id=organization_id,
        role='sales',
        is_active=True,
    ).first()
    if not user:
        flash('Tài khoản Sales được chọn không hợp lệ hoặc đã bị khóa.', 'danger')
        return redirect(url_for('settings'))
    if not SalesProductCost.query.filter_by(
        organization_id=organization_id,
        employee_code=employee_code,
    ).first():
        flash('Chưa có giá vốn đã đồng bộ cho mã nhân viên này.', 'warning')
        return redirect(url_for('settings'))
    if mapping:
        mapping.user_id = user.id
    else:
        mapping = SalesCostMapping(
            organization_id=organization_id,
            employee_code=employee_code,
            user_id=user.id,
        )
        db.session.add(mapping)
    backfill_missing_commission_snapshots(organization_id, user.id)
    record_audit('commission.employee_map', 'SalesCostMapping', mapping.id or employee_code, {
        'user_id': user.id,
    })
    db.session.commit()
    flash(f'Đã ghép mã nhân viên {employee_code} với tài khoản Sales.', 'success')
    return redirect(url_for('settings'))


@app.route('/settings/add', methods=['POST'])
def add_setting():
    key = request.form.get('key')
    value = request.form.get('value')
    description = request.form.get('description')
    if not key:
        flash('Key là bắt buộc', 'danger')
        return redirect(url_for('settings'))
    existing = Setting.query.filter_by(key=key, organization_id=active_organization_id()).first()
    if existing:
        existing.value = value
        existing.description = description
    else:
        existing = Setting(
            organization_id=active_organization_id(), key=key, value=value, description=description
        )
        db.session.add(existing)
    record_audit('setting.upsert', 'Setting', existing.id if existing.id else key, {'key': key})
    db.session.flush()
    db.session.commit()
    flash('Đã lưu setting', 'success')
    return redirect(url_for('settings'))


@app.route('/settings/<int:s_id>/edit', methods=['GET', 'POST'])
def edit_setting(s_id):
    s = Setting.query.filter_by(id=s_id, organization_id=active_organization_id()).first_or_404()
    if request.method == 'POST':
        s.value = request.form.get('value')
        s.description = request.form.get('description')
        record_audit('setting.update', 'Setting', s.id, {'key': s.key})
        db.session.commit()
        flash('Đã cập nhật setting', 'success')
        return redirect(url_for('settings'))
    return render_template('setting_form.html', s=s)


# ---------------------------------------------------------------------------
# Facebook sync — durable job when PostgreSQL + Redis/Celery are configured
# ---------------------------------------------------------------------------

def _run_facebook_sync(job_id=None):
    """Run one sync and save its visible state in the database."""
    try:
        with app.app_context():
            job = SyncJob.query.filter_by(id=job_id).first() if job_id else None
            if job:
                g.organization_id = job.organization_id
            if job:
                job.status = 'running'
                job.started_at = datetime.utcnow()
                job.message = 'Đang đồng bộ Facebook...'
                db.session.commit()
            t0 = time.time()
            logger.info("START background Facebook sync")
            messages = fetch_managed_facebook_messages(
                *get_facebook_sync_limits(),
            )
            if not messages:
                # Still refresh the recovery copy: an empty API result must
                # never erase customers already stored in the database.
                try:
                    write_customer_snapshot()
                except Exception:
                    logger.exception('Could not write customer snapshot')
                if job:
                    job.status = 'warning'
                    job.message = 'Không tìm thấy khách nào đã cung cấp SĐT trong các hội thoại được quét.'
                    job.finished_at = datetime.utcnow()
                    db.session.commit()
                logger.info("END background Facebook sync: no customers (%.2fs)", time.time() - t0)
                return

            imported, updated = import_facebook_messages(messages)
            # A snapshot failure must not mark an already committed import as failed.
            try:
                write_customer_snapshot()
            except Exception:
                logger.exception('Could not write customer snapshot')
            if job:
                job.status = 'success'
                job.imported = imported
                job.updated = updated
                job.message = f'Đã đồng bộ {imported} khách mới và cập nhật {updated} khách.'
                job.finished_at = datetime.utcnow()
                db.session.commit()
            logger.info("END background Facebook sync: imported=%d updated=%d (%.2fs)",
                        imported, updated, time.time() - t0)
    except Exception as exc:
        logger.exception("Background Facebook sync FAILED")
        with app.app_context():
            if job_id:
                db.session.rollback()
                job = SyncJob.query.filter_by(id=job_id).first()
                if job:
                    job.status = 'error'
                    job.message = f'Đồng bộ thất bại: {exc}'
                    job.finished_at = datetime.utcnow()
                    db.session.commit()


if celery:
    @celery.task(name='crmhay.facebook_sync', bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
    def facebook_sync_task(self, job_id):
        _run_facebook_sync(job_id)


@app.route('/customers/sync-facebook', methods=['POST'])
def sync_facebook_customers():
    configured = bool(get_facebook_token())

    if not configured:
        flash('Chưa cấu hình token Facebook hợp lệ. Thêm FACEBOOK_PAGE_ACCESS_TOKEN hoặc FACEBOOK_SYSTEM_USER_ACCESS_TOKEN.', 'danger')
        return redirect(url_for('customers'))

    active_job = SyncJob.query.filter(
        SyncJob.organization_id == active_organization_id(),
        SyncJob.status.in_(('queued', 'running')),
    ).first()
    if active_job:
        flash('Đang có một tác vụ đồng bộ Facebook. Vui lòng chờ hoàn tất.', 'info')
        return redirect(url_for('customers', sync_job=active_job.id))

    job = SyncJob(
        id=str(uuid.uuid4()),
        organization_id=active_organization_id(),
        status='queued',
        message='Đang xếp hàng đồng bộ Facebook...',
    )
    db.session.add(job)
    db.session.commit()

    if celery:
        facebook_sync_task.delay(job.id)
    else:
        # Fallback for local development only. Render production should set REDIS_URL.
        thread = threading.Thread(target=_run_facebook_sync, args=(job.id,), daemon=True)
        thread.start()

    flash('Đã bắt đầu đồng bộ Facebook. Trang sẽ tự cập nhật khi hoàn tất.', 'info')
    return redirect(url_for('customers', sync_job=job.id))


@app.route('/customers/sync-facebook/status')
def sync_facebook_status():
    """JSON endpoint for polling the current or requested durable job."""
    job_id = request.args.get('job_id')
    job_query = SyncJob.query.filter_by(organization_id=active_organization_id())
    if job_id:
        job_query = job_query.filter_by(id=job_id)
    job = job_query.order_by(SyncJob.created_at.desc()).first()
    if not job:
        return {'running': False, 'result': None, 'message': ''}
    return {'running': job.status in ('queued', 'running'), 'result': job.status,
            'message': job.message or '', 'imported': job.imported, 'updated': job.updated,
            'started_at': job.started_at.isoformat() if job.started_at else None,
            'finished_at': job.finished_at.isoformat() if job.finished_at else None}


@app.route('/facebook/import', methods=['GET', 'POST'])
def facebook_import_legacy():
    flash('Chức năng đồng bộ Facebook đã được chuyển sang tab Khách hàng.', 'info')
    return redirect(url_for('customers'))


@app.route('/facebook/export')
def facebook_export():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['id', 'name', 'first_name', 'last_name', 'facebook_id', 'conversation_id', 'email', 'phone', 'location', 'page_name', 'gender', 'locale', 'message_count', 'tags', 'last_message_date', 'source', 'profile_pic'])

    customers_list = visible_customer_query().order_by(Customer.created_at.desc()).all()
    for customer in customers_list:
        writer.writerow([
            customer.id,
            customer.name,
            customer.first_name or '',
            customer.last_name or '',
            customer.facebook_id or '',
            customer.conversation_id or '',
            customer.email or '',
            customer.phone or '',
            customer.location or '',
            customer.page_name or '',
            customer.gender or '',
            customer.locale or '',
            customer.message_count or 0,
            customer.tags or '',
            customer.last_message_date.strftime('%Y-%m-%d %H:%M:%S') if customer.last_message_date else '',
            customer.source or '',
            customer.profile_pic or '',
        ])

    csv_data = output.getvalue()
    return Response(csv_data, mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename=facebook_customers.csv'})


# ---------------------------------------------------------------------------
# Mobile REST API — token-based auth, no CSRF
# ---------------------------------------------------------------------------

class ApiToken(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), unique=True, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    user = db.relationship('User', backref=db.backref('api_tokens', lazy=True))


def api_login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        auth = request.headers.get('Authorization', '')
        if not auth.startswith('Bearer '):
            return {'error': 'Token bắt buộc.'}, 401
        token_str = auth[7:]
        token_obj = ApiToken.query.filter_by(token=token_str).first()
        if not token_obj or not token_obj.user.is_active:
            return {'error': 'Token không hợp lệ hoặc tài khoản bị khóa.'}, 401
        request._api_user = token_obj.user
        return view(*args, **kwargs)
    return wrapped


def api_current_user():
    return getattr(request, '_api_user', None)


def api_visible_customer_query():
    user = api_current_user()
    query = Customer.query
    if user.role != 'admin':
        query = query.filter(Customer.assigned_user_id == user.id)
    return query


def serialize_customer(c):
    return {
        'id': c.id, 'name': c.name, 'first_name': c.first_name,
        'last_name': c.last_name, 'facebook_id': c.facebook_id,
        'email': c.email, 'phone': c.phone, 'notes': c.notes,
        'location': c.location, 'page_name': c.page_name,
        'tags': c.tags, 'source': c.source,
        'profile_pic': c.profile_pic,
        'message_count': c.message_count or 0,
        'message_excerpt': c.message_excerpt,
        'points': c.points or 0,
        'last_message_date': c.last_message_date.isoformat() if c.last_message_date else None,
        'created_at': c.created_at.isoformat() if c.created_at else None,
        'assigned_user_id': c.assigned_user_id,
    }


def serialize_order(o):
    return {
        'id': o.id, 'code': o.code, 'total_amount': o.total_amount,
        'paid_amount': o.paid_amount or 0,
        'status': o.status, 'note': o.note,
        'delivery_address': o.delivery_address,
        'discount_amount': o.discount_amount, 'vat_amount': o.vat_amount,
        'payment_details': o.payment_details,
        'points_awarded': o.points_awarded or 0,
        'customer_name': o.customer.name if o.customer else None,
        'customer_id': o.customer_id,
        'created_at': o.created_at.isoformat() if o.created_at else None,
        'items': [{
            'id': item.id, 'product_code': item.product_code,
            'product_name': item.product_name, 'unit': item.unit,
            'quantity': item.quantity, 'unit_price': item.unit_price,
        } for item in o.items],
    }


@app.route('/api/login', methods=['POST'])
def api_login():
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip().lower()
    password = data.get('password') or ''
    user = User.query.filter_by(username=username, is_active=True).first()
    if not user or not check_password_hash(user.password_hash, password):
        return {'error': 'Tên đăng nhập hoặc mật khẩu không đúng.'}, 401
    token_str = secrets.token_urlsafe(48)
    db.session.add(ApiToken(token=token_str, user_id=user.id))
    user.last_login_at = datetime.utcnow()
    db.session.commit()
    return {'token': token_str, 'user': {'id': user.id, 'username': user.username, 'role': user.role}}


@app.route('/api/logout', methods=['POST'])
@api_login_required
def api_logout():
    auth = request.headers.get('Authorization', '')[7:]
    ApiToken.query.filter_by(token=auth).delete()
    db.session.commit()
    return {'ok': True}


@app.route('/api/dashboard')
@api_login_required
def api_dashboard():
    user = api_current_user()
    # Temporarily set session user for visible_customer_query reuse
    now = datetime.utcnow()
    month_start = datetime(now.year, now.month, 1)
    cq = api_visible_customer_query()
    oq = Order.query.join(Customer).filter(Customer.id.in_(cq.with_entities(Customer.id)))
    return {
        'customer_count': cq.count(),
        'phone_count': cq.filter(Customer.phone.isnot(None), Customer.phone != '').count(),
        'order_count': oq.count(),
        'revenue': float(oq.with_entities(func.coalesce(func.sum(Order.total_amount), 0)).scalar() or 0),
        'month_revenue': float(oq.with_entities(func.coalesce(func.sum(Order.total_amount), 0)).filter(
            Order.created_at >= month_start).scalar() or 0),
        'status_summary': [{'status': s, 'count': c} for s, c in oq.with_entities(
            Order.status, func.count(Order.id)).group_by(Order.status).all()],
    }


@app.route('/api/customers')
@api_login_required
def api_customers():
    q = request.args.get('q', '')
    query = api_visible_customer_query()
    if q:
        query = query.filter(db.or_(
            Customer.name.contains(q), Customer.phone.contains(q),
            Customer.facebook_id.contains(q), Customer.email.contains(q),
            Customer.tags.contains(q),
        ))
    items = query.order_by(Customer.created_at.desc()).limit(200).all()
    return {'customers': [serialize_customer(c) for c in items]}


@app.route('/api/customers/<int:c_id>')
@api_login_required
def api_customer_detail(c_id):
    c = api_visible_customer_query().filter(Customer.id == c_id).first()
    if not c:
        return {'error': 'Không tìm thấy khách hàng.'}, 404
    orders_list = Order.query.filter_by(customer_id=c.id).order_by(Order.created_at.desc()).all()
    return {'customer': serialize_customer(c), 'orders': [serialize_order(o) for o in orders_list]}


@app.route('/api/customers/<int:c_id>', methods=['PUT'])
@api_login_required
def api_update_customer(c_id):
    c = api_visible_customer_query().filter(Customer.id == c_id).first()
    if not c:
        return {'error': 'Không tìm thấy khách hàng.'}, 404
    data = request.get_json(silent=True) or {}
    for field in ('name', 'phone', 'email', 'notes', 'location', 'tags', 'facebook_id'):
        if field in data:
            setattr(c, field, data[field])
    db.session.commit()
    return {'customer': serialize_customer(c)}


@app.route('/api/customers', methods=['POST'])
@api_login_required
def api_add_customer():
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name:
        return {'error': 'Tên là bắt buộc.'}, 400
    user = api_current_user()
    c = Customer(
        name=name,
        facebook_id=data.get('facebook_id'),
        email=data.get('email'),
        phone=data.get('phone'),
        notes=data.get('notes'),
        location=data.get('location'),
        tags=data.get('tags'),
        assigned_user_id=user.id if user.role == 'sales' else None,
    )
    db.session.add(c)
    db.session.commit()
    return {'customer': serialize_customer(c)}, 201


@app.route('/api/orders')
@api_login_required
def api_orders():
    cq = api_visible_customer_query()
    query = Order.query.join(Customer).filter(Customer.id.in_(cq.with_entities(Customer.id)))
    status = request.args.get('status', '').strip()
    if status:
        query = query.filter(Order.status == status)
    items = query.order_by(Order.created_at.desc()).limit(200).all()
    return {'orders': [serialize_order(o) for o in items]}


@app.route('/api/orders', methods=['POST'])
@api_login_required
def api_create_order():
    data = request.get_json(silent=True) or {}
    customer_id = data.get('customer_id')
    c = api_visible_customer_query().filter(Customer.id == customer_id).first()
    if not c:
        return {'error': 'Khách hàng không hợp lệ.'}, 400
    raw_items = data.get('items', [])
    if not raw_items:
        return {'error': 'Cần ít nhất một sản phẩm.'}, 400
    items = []
    for ri in raw_items:
        try:
            item = OrderItem(
                product_code=(ri.get('product_code') or '').strip(),
                product_name=(ri.get('product_name') or '').strip(),
                unit=(ri.get('unit') or '').strip(),
                quantity=max(float(ri.get('quantity') or 0), 0),
                unit_price=max(float(ri.get('unit_price') or 0), 0),
            )
        except (ValueError, TypeError):
            return {'error': 'Số lượng / đơn giá không hợp lệ.'}, 400
        items.append(item)
    try:
        discount = max(float(data.get('discount_amount') or 0), 0)
        vat = max(float(data.get('vat_amount') or 0), 0)
        paid_amount = float(data.get('paid_amount') or 0)
    except (ValueError, TypeError):
        return {'error': 'Chiết khấu, VAT hoặc số tiền đã thu không hợp lệ.'}, 400
    if not all(math.isfinite(value) for value in (discount, vat, paid_amount)) or paid_amount < 0:
        return {'error': 'Số tiền đã thu phải là số không âm hợp lệ.'}, 400
    total = max(sum(i.quantity * i.unit_price for i in items) - discount + vat, 0)
    api_user = api_current_user()
    order = Order(
        organization_id=api_user.organization_id,
        customer_id=c.id,
        code=f"DH{datetime.utcnow():%Y%m%d%H%M%S}{c.id}",
        total_amount=total, status=data.get('status') or 'Mới',
        note=(data.get('note') or '').strip(),
        delivery_address=(data.get('delivery_address') or '').strip(),
        payment_details=(data.get('payment_details') or '').strip(),
        discount_amount=discount, vat_amount=vat,
        paid_amount=paid_amount,
        sales_user_id=(
            api_user.id if api_user.role == 'sales' else c.assigned_user_id
        ),
    )
    db.session.add(order)
    order.items.extend(items)
    db.session.flush()
    snapshot_order_item_costs(order)
    db.session.commit()
    update_customer_points(c.id)
    return {'order': serialize_order(order)}, 201


if __name__ == '__main__':
    init_db()
    app.run(debug=True)
else:
    init_db()
